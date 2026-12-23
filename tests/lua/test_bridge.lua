-- Lua 5.1 contract tests: isolated plugin globals, coroutine SDK, no disk/network writes.
local root = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
local plugin = root .. 'plugins/LRDevelopAgent.lrplugin/'
package.path = plugin .. '?.lua;' .. package.path
local Json = require 'Json'
local Params = require 'Params'
local nativePcall = pcall
local function pack(...) return {n=select('#', ...), ...} end
local function eq(a, b) return Json.encode(a) == Json.encode(b) end
local function clone(value, seen)
    if type(value) ~= 'table' or value == Json.null then return value end
    seen = seen or {}
    if seen[value] then return seen[value] end
    -- SDK copies retain Lua/JSON array representation; wire roundtrips would change it.
    local out = Json.isArray(value) and Json.array() or {}; seen[value] = out
    for key, item in pairs(value) do out[key] = clone(item, seen) end
    return out
end
local function mock()
    local w = {time=100.125, prefs={}, tasks={}, calls={}, sleeps={}, logs={}, executors={},
        executions={}, writes=0, polls=0, results=0, prepares=0, depth=0, plainDepth=0,
        contextDepth=0, imports={}, epoch='epoch-A', queued={}, claims={}}
    local env = setmetatable({}, {__index=_G}); env._G = env
    w.env = env
    env._PLUGIN = {path=plugin}
    env.pcall = function(fn, ...)
        w.plainDepth = w.plainDepth + 1
        local r = pack(nativePcall(fn, ...))
        w.plainDepth = w.plainDepth - 1
        return unpack(r, 1, r.n)
    end
    env.io = {open=function(path, mode)
        assert(path == plugin .. '/bridge.log' or path == plugin .. 'bridge.log')
        assert(mode == 'a', 'log must append')
        if w.logOpenError then error('secret log path') end
        if w.logUnavailable then return nil end
        return {write=function(_, line)
            if w.logWriteError then error('secret disk error') end
            w.logs[#w.logs + 1] = line
        end, close=function() w.closed = (w.closed or 0) + 1 end}
    end}
    function w:boundary(name)
        assert(self.depth > 0 and self.contextDepth > 0 and self.plainDepth == 0,
            'yield must have SDK pcall + context, not native pcall: ' .. name)
        if self.hook then self.hook(name) end
        if name ~= 'sleep' and self.yields and self.yields[name] then coroutine.yield(name) end
        if self.throws and self.throws[name] then error('raw secret SDK/HTTP error') end
    end
    w.sdk = {
        LrTasks={}, LrFunctionContext={},
        LrPrefs={prefsForPlugin=function() w:boundary('prefs'); return w.prefs end},
        LrDate={currentTime=function() w:boundary('clock'); return w.time end,
            timeToPosixDate=function(t) w:boundary('posix'); return t + 978307200 end},
        LrHttp={},
    }
    function w.sdk.LrTasks.pcall(fn, ...)
        w.depth = w.depth + 1
        local r = pack(nativePcall(fn, ...))
        w.depth = w.depth - 1
        return unpack(r, 1, r.n)
    end
    function w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler(fn)
        if w.scheduleError then error('raw secret schedule error') end
        w.tasks[#w.tasks + 1] = coroutine.create(fn)
    end
    function w.sdk.LrTasks.startAsyncTask() error('must not attach default error dialog') end
    function w.sdk.LrTasks.sleep(delay)
        w:boundary('sleep')
        w.sleeps[#w.sleeps + 1] = delay
        w.time = w.time + delay
        coroutine.yield('sleep')
    end
    function w.sdk.LrTasks.canYield() return coroutine.running() ~= nil end
    function w.sdk.LrFunctionContext.callWithContext(_, fn)
        w.contextDepth = w.contextDepth + 1
        local r = pack(nativePcall(function()
            w:boundary('context')
            return fn({})
        end))
        w.contextDepth = w.contextDepth - 1
        if not r[1] then error(r[2], 0) end
        return unpack(r, 2, r.n)
    end
    function w:job(id, action, instance)
        local job = {protocol=1, instance_id=instance or self.instance, server_epoch=self.epoch,
            request_id=id or 'request-1', action=action or 'snapshot', path='/photos/a.nef'}
        if action == 'apply' or action == 'work_apply' then
            job.expected_token='token-1'; job.params={Exposure2012=1}
            job.target={catalog_id='/catalog/main.lrcat', photo_id='10', path=job.path}
        end
        if action == 'work_snapshot' or action == 'snapshot_probe' then
            job.target={catalog_id='/catalog/main.lrcat', photo_id='10', path=job.path}
        elseif action == 'work_apply' then
            job.workflow={mode='work', session_id='s', candidate_id='a', version=1}
        end
        return job
    end
    function w:reply(value, status) return Json.encode(value), {status=status or 200} end
    function w.sdk.LrHttp.post(url, body, headers, method, timeout, ...)
        assert(select('#', ...) == 0, 'do not invent an SDK redirect option')
        assert(method == 'POST' and timeout == 2)
        assert(url:match('^http://127%.0%.0%.1:%d+/bridge/(%a+)$'), 'loopback only')
        assert(eq(headers, {{field='Content-Type', value='application/json'},
            {field='X-Palantir-Client', value='lightroom'}}))
        local route = url:match('/bridge/(%a+)$')
        local payload = Json.decode(body)
        assert(payload.protocol == 1 and type(payload.instance_id) == 'string')
        w.instance = payload.instance_id
        w.calls[#w.calls + 1] = {route=route, payload=payload, body=body, url=url, time=w.time}
        if route == 'poll' then
            w.polls = w.polls + 1
            assert(type(payload.ready) == 'boolean', 'poll must explicitly send boolean ready')
            assert(eq(payload, {protocol=1, instance_id=w.instance, ready=payload.ready}))
        elseif route == 'result' then w.results = w.results + 1
        elseif route == 'prepare' then w.prepares = w.prepares + 1 end
        w:boundary(route)
        if w.respond then
            local r = pack(w.respond(route, payload, body))
            if r.n > 0 then return unpack(r, 1, r.n) end
        end
        if route == 'poll' then
            -- Match Python: ready=false refreshes heartbeat/epoch without claiming.
            local job = payload.ready and table.remove(w.queued, 1) or false
            if type(job) == 'function' then job = job() end
            if job then w.claims[#w.claims + 1] = job.request_id end
            return w:reply({protocol=1, server_epoch=w.epoch, job=job or false})
        elseif route == 'prepare' then
            return w:reply({ok=true, backup_path='/backup/before.json'})
        end
        return w:reply({ok=true})
    end
    env.import = function(name)
        w.imports[#w.imports + 1] = name
        if not w.sdk[name] then error('raw secret missing SDK ' .. name) end
        return w.sdk[name]
    end
    w.loaded = {Json=Json, Params=Params}
    w.loaded.BridgeCommands = {new=function(ctx)
        w:boundary('new')
        assert(type(ctx.instanceId) == 'string' and type(ctx.alive) == 'function'
            and type(ctx.prepare) == 'function' and type(ctx.log) == 'function')
        w.executors[#w.executors + 1] = ctx
        local number = #w.executors
        return {execute=function(_, job)
            assert(ctx.alive())
            w.executions[#w.executions + 1] = {job=job, executor=number}
            w:boundary('execute')
            if w.execute then return w.execute(ctx, job) end
            return {ok=true, code='ok', snapshot={expected_token='token-' .. number}}
        end}
    end}
    env.require = function(name)
        if w.requireError == name then error('raw secret require error') end
        if w.loaded[name] then return w.loaded[name] end
        assert(name == 'Bridge' or name == 'SnapshotWriteProbe' or name == 'LrOps', 'unexpected dependency ' .. name)
        local chunk = assert(loadfile(plugin .. name .. '.lua')); setfenv(chunk, env)
        local result = chunk(); w.loaded[name] = result
        return result
    end
    function w:entry(name)
        local chunk = assert(loadfile(plugin .. name .. '.lua')); setfenv(chunk, env)
        local ok = nativePcall(chunk)
        assert(ok, 'entrypoint leaked an error')
    end
    function w:load() self.bridge = env.require('Bridge'); return self.bridge end
    function w:realCommands()
        self.loaded.Params = require 'Params'
        local chunk = assert(loadfile(plugin .. 'BridgeCommands.lua')); setfenv(chunk, env)
        self.loaded.BridgeCommands = chunk()
    end
    function w:start() self:load().start() end
    function w:step(index)
        local co = self.tasks[index or #self.tasks]
        assert(co, 'task was not scheduled')
        if coroutine.status(co) == 'dead' then return 'dead' end
        local ok, why = coroutine.resume(co)
        assert(ok, 'async exception escaped protection')
        return coroutine.status(co) == 'dead' and 'dead' or why
    end
    function w:cycles(n)
        for _ = 1, n do
            local found = false
            for _ = 1, 100 do
                local why = self:step()
                if why == 'sleep' or why == 'dead' then found = true; break end
            end
            assert(found, 'busy loop')
        end
    end
    function w:has(code)
        return table.concat(self.logs):find(' ' .. code .. '\n', 1, true) ~= nil
    end
    return w
end
if ... == 'fixture' then return {mock=mock, Json=Json} end
local count = 0
local function test(name, fn)
    local w = mock()
    local ok, err = nativePcall(fn, w)
    if not ok then error(name .. ': ' .. tostring(err), 0) end
    for _, call in ipairs(w.calls) do
        if call.route == 'poll' then
            assert(type(call.payload.ready) == 'boolean', 'every poll sends boolean ready')
            assert(eq(call.payload, {protocol=1, instance_id=call.payload.instance_id, ready=call.payload.ready}))
        end
    end
    for _, line in ipairs(w.logs) do
        assert(line:match('^PALANTIR_BRIDGE %d+ [%w_]+ [%w_.:%-]+ [%w_]+\n$'), 'fixed log schema')
        assert(not line:find('secret') and not line:find('/photos'), 'private text leaked')
    end
    count = count + 1; print('PASS ' .. name)
end

test('require is SDK-free; init schedules once and shutdown cancels at top level', function(w)
    w:load(); assert(#w.imports == 0 and #w.tasks == 0)
    w:entry('BridgeInit'); w:entry('BridgeInit'); w.bridge.start()
    assert(#w.tasks == 1)
    w:cycles(1); assert(w.polls == 1 and w.sleeps[1] == .5)
    w:entry('BridgeShutdown'); w:entry('BridgeShutdown'); assert(w:step() == 'dead')
    assert(w.polls == 1)
end)
test('default-on independent of localMode and custom bridgePort', function(w)
    w.prefs.localMode=false; w.prefs.localPort=9999; w.prefs.bridgePort=8877
    w:start(); w:cycles(1)
    assert(w.calls[1].url == 'http://127.0.0.1:8877/bridge/poll')
end)
test('default port is 8766, not local model port', function(w)
    w:start(); w:cycles(1)
    assert(w.calls[1].url == 'http://127.0.0.1:8766/bridge/poll')
end)
for _, value in ipairs({false, 0, 'false'}) do
    test('only explicit false disables: ' .. tostring(value), function(w)
        w.prefs.bridgeEnabled=value; w:start(); w:cycles(1)
        assert(w.polls == (value == false and 0 or 1))
    end)
end
for _, value in ipairs({0, -1, 65536, 8766.5, '8766', '8766/evil', true, math.huge}) do
    test('invalid port fails closed: ' .. tostring(value), function(w)
        w.prefs.bridgePort=value; w:start(); w:cycles(1)
        assert(w.polls == 0 and w:has('invalid_config'))
    end)
end
test('preference disable after HTTP yield prevents execution', function(w)
    w.queued={function() return w:job() end}; w.yields={poll=true}
    w:start(); assert(w:step() == 'poll'); w.prefs.bridgeEnabled=false
    assert(w:step() == 'dead'); assert(#w.executions == 0)
end)
test('stop and restart use distinct generation at identical startup time', function(w)
    w:start(); w:cycles(1); local first = w.instance
    w.bridge.stop(); w.time=100.125; w.bridge.start(); w:cycles(1)
    assert(first ~= w.instance and #w.tasks == 2)
    assert(w:step(1) == 'dead')
end)
test('module reload immediately invalidates old task and executor', function(w)
    w.queued={function() return w:job() end}; w.yields={execute=true}
    w:start(); assert(w:step() == 'execute')
    local old = w.executors[1]; w.loaded.Bridge=nil; w:load()
    assert(not old.alive()); w.bridge.start(); w:cycles(1)
    assert(w:step(1) == 'dead' and w.results == 0)
end)
for _, boundary in ipairs({'poll', 'execute', 'prepare', 'result', 'sleep', 'new', 'prefs', 'clock', 'posix'}) do
    test('shutdown gates yielding boundary ' .. boundary, function(w)
        w.queued={function() return w:job('one', 'apply') end}
        w.execute=function(ctx, job)
            ctx.prepare(job, {settings={Exposure2012=0}})
            if ctx.alive() then w.writes=w.writes+1 end
            return {ok=true, code='ok'}
        end
        w.yields={[boundary]=true}; w:start()
        local reached=false
        for _ = 1, 50 do if w:step() == boundary then reached=true; break end end
        assert(reached); local calls, writes = #w.calls, w.writes
        w:entry('BridgeShutdown'); assert(w:step() == 'dead')
        assert(#w.calls == calls and w.writes == writes)
    end)
end
for _, name in ipairs({'LrTasks', 'LrFunctionContext', 'LrPrefs', 'LrHttp', 'LrDate'}) do
    test('missing namespace is guarded: ' .. name, function(w)
        w.sdk[name]=nil; w:entry('BridgeInit')
        if #w.tasks > 0 then w:cycles(1) end
        assert(w.polls == 0 and w:has('sdk_unavailable'))
    end)
end
for _, spec in ipairs({{'LrTasks','pcall'}, {'LrTasks','sleep'},
    {'LrTasks','startAsyncTaskWithoutErrorHandler'}, {'LrFunctionContext','callWithContext'},
    {'LrPrefs','prefsForPlugin'}, {'LrHttp','post'}, {'LrDate','currentTime'}}) do
    test('missing API is guarded: ' .. spec[1] .. '.' .. spec[2], function(w)
        w.sdk[spec[1]][spec[2]]=nil; w:entry('BridgeInit')
        if #w.tasks > 0 then w:cycles(1) end
        assert(w.polls == 0 and w:has('sdk_unavailable'))
    end)
end
for _, name in ipairs({'Bridge', 'Json', 'BridgeCommands'}) do
    test('guarded require failure: ' .. name, function(w)
        w.requireError=name; w:entry('BridgeInit')
        if #w.tasks > 0 then w:cycles(1) end
        w:entry('BridgeShutdown'); assert(w.polls == 0 and #w.logs > 0)
    end)
end
test('shutdown still cancels retained state if require fails', function(w)
    w:start(); w:cycles(1); w.requireError='Bridge'
    w:entry('BridgeShutdown'); assert(w:step() == 'dead')
end)
test('missing import and failing scheduler never escape init', function(w)
    w.env.import=nil; w:entry('BridgeInit'); assert(w:has('sdk_unavailable'))
end)
test('scheduler exception is log-only', function(w)
    w.scheduleError=true; w:entry('BridgeInit'); assert(#w.tasks == 0 and #w.logs > 0)
end)
test('no-service backoff .5/1/2/5 with reconnect reset', function(w)
    w.respond=function(route)
        if route == 'poll' and (w.polls <= 5 or w.polls == 7) then
            return nil, {error={name='raw secret', errorCode='cannotConnectToHost'}}
        end
    end
    w:start(); w:cycles(8)
    assert(eq(w.sleeps, {.5, 1, 2, 5, 5, .5, .5, .5}))
    assert(w.polls == 8 and w:has('transport_failed'))
end)
test('HTTP exceptions are normalized and reconnect', function(w)
    w.throws={poll=true}; w:start(); w:cycles(2); w.throws=nil; w:cycles(1)
    assert(w.polls == 3 and w:has('transport_failed'))
end)
local badResponses = {
    {'status absent', '{}', {}}, {'non200', '{}', {status=201}},
    {'redirect', '{}', {status=302, {field='Location', value='https://evil.test/'}}},
    {'location with 200', '{}', {status=200, {field='Location', value='https://evil.test/'}}},
    {'HTTP error', '{}', {status=200, error={name='raw secret'}}},
    {'not string', {}, {status=200}}, {'too large', string.rep(' ', 1048577), {status=200}},
    {'duplicate JSON keys', '{"protocol":1,"protocol":1}', {status=200}},
    {'trailing JSON', '{}{}', {status=200}}, {'array', '[]', {status=200}},
    {'null', 'null', {status=200}}, {'server error', '{"error":"raw secret"}', {status=200}},
    {'wrong version', '{"protocol":2,"server_epoch":"A","job":false}', {status=200}},
    {'numeric epoch', '{"protocol":1,"server_epoch":1,"job":false}', {status=200}},
    {'no job', '{"protocol":1,"server_epoch":"A"}', {status=200}},
    {'null job', '{"protocol":1,"server_epoch":"A","job":null}', {status=200}},
    {'unknown key', '{"protocol":1,"server_epoch":"A","job":false,"extra":1}', {status=200}},
}
for _, spec in ipairs(badResponses) do
    test('strict transport rejects ' .. spec[1], function(w)
        w.respond=function() return spec[2], spec[3] end
        w:start(); w:cycles(1); assert(#w.executions == 0 and w:has('transport_failed'))
    end)
end
test('exactly 1MiB valid JSON and string status 200 accepted', function(w)
    local body=Json.encode({protocol=1, server_epoch='A', job=false})
    body=body .. string.rep(' ', 1048576 - #body)
    w.respond=function() return body, {status='200'} end
    w:start(); w:cycles(1); assert(not w:has('transport_failed'))
end)
for _, change in ipairs({{'protocol',2}, {'instance_id','foreign'}, {'server_epoch','old'},
    {'request_id',''}, {'action','delete'}, {'path',''}, {'params',Json.array()},
    {'target',Json.null}, {'expected_token',false}, {'extra',true}}) do
    test('invalid job never executes: ' .. change[1], function(w)
        w.queued={function() local j=w:job(); j[change[1]]=change[2]; return j end}
        w:start(); w:cycles(1); assert(#w.executions == 0)
    end)
end
-- Exercise the production validator both directly and through decoded HTTP jobs.
-- Non-JSON Lua tables/numbers are tested directly so encoder rejection cannot hide
-- a weakened Run:validJob. Every wire-encodable negative also goes through poll.
local overBudgetCurve={}
for i=0,64 do overBudgetCurve[#overBudgetCurve+1]=i*255/64; overBudgetCurve[#overBudgetCurve+1]=i*255/64 end
local invalidCurves={
    {'scalar number', 0}, {'boolean', false}, {'string', '[0,0,255,255]'},
    {'null', Json.null}, {'empty object', {}}, {'empty array', Json.array()},
    {'nested pairs', {{0,0},{255,255}}}, {'nested coordinate', {0,0,{128,128},255,255}},
    {'object point', {0,0,{x=128,y=128},255,255}}, {'odd length', {0,0,255}},
    {'one point', {0,0}}, {'boolean coordinate', {0,false,255,255}},
    {'string coordinate', {0,'0',255,255}}, {'null hole', {0,Json.null,255,255}},
    {'numeric string keys', {['1']=0,['2']=0,['3']=255,['4']=255}},
    {'negative coordinate', {0,0,100,-1,255,255}}, {'coordinate above 255', {0,0,100,256,255,255}},
    {'wrong first x endpoint', {1,1,255,255}}, {'wrong last x endpoint', {0,0,254,255}},
    {'duplicate x', {0,0,0,100,255,255}}, {'decreasing x', {0,0,160,80,100,120,255,255}},
    {'decreasing y', {0,0,80,160,160,80,255,255}}, {'over point budget', overBudgetCurve},
    {'sparse array', {[1]=0,[2]=0,[4]=255,[5]=255}, true},
    {'mixed keys', {0,0,255,255,extra=1}, true},
    {'NaN coordinate', {0,0,100,0/0,255,255}, true},
    {'infinite coordinate', {0,0,100,math.huge,255,255}, true},
    {'negative infinite coordinate', {0,0,100,-math.huge,255,255}, true},
}
for _, action in ipairs({'apply', 'work_apply'}) do
    for _, def in ipairs(Params.curves) do
        for index,points in ipairs({{0,1,255,255},{0,0,255,254},{0,24,128,100,255,230}}) do
            test('P0-2 free Y validJob/poll '..action..'/'..def.name..'/'..index,function(w)
                w:start(); w:cycles(1)
                local run=w.env.PALANTIR_BRIDGE_STATE.current
                local job=w:job('free-curve',action); job.params={[def.name]=points}
                assert(run:validJob(job))
                w.queued={job}; w:cycles(1)
                assert(#w.executions==1 and eq(w.executions[1].job.params,job.params))
                assert(w.results==1 and not w:has('transport_failed'))
            end)
        end
        for _, spec in ipairs(invalidCurves) do
            test('B real validJob/poll rejects ' .. action .. ' ' .. def.name .. ': ' .. spec[1], function(w)
                w:start(); w:cycles(1)
                local run=w.env.PALANTIR_BRIDGE_STATE.current
                local job=w:job('bad-curve', action); job.params={[def.name]=spec[2], Exposure2012=1}
                assert(not run:validJob(job), 'curve target must use strict write validation')
                if not spec[3] then
                    w.queued={job}; w:cycles(1)
                    assert(eq(w.claims, {'bad-curve'}) and w:has('transport_failed'))
                end
                assert(#w.executions == 0 and w.results == 0 and w.prepares == 0 and w.writes == 0)
            end)
        end
    end
    test('A finite scalar transport admission is unchanged: ' .. action, function(w)
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local job=w:job('scalars', action); job.params={UnknownScalar=1.25}
        for i, def in ipairs(Params.list) do
            if i <= 63 then job.params[def.name]=def.max+0.125 end
        end
        -- Ranges/steps/unknown names still belong to the worker, not transport;
        -- all vocabularies now share the explicit 64-entry transport budget.
        assert(#Params.list == 111 and run:validJob(job))
        w.queued={job}; w:cycles(1)
        assert(#w.executions == 1 and eq(w.executions[1].job.params, job.params))
        assert(w.results == 1 and not w:has('transport_failed'))
    end)
    for _, key in ipairs({'Exposure2012', 'UnknownScalar', 'ToneCurvePV2012Alpha', 'ToneCurveName2012'}) do
        test('A noncurve values remain finite-only: ' .. action .. ' ' .. key, function(w)
            w:start(); w:cycles(1)
            local run=w.env.PALANTIR_BRIDGE_STATE.current
            for _, value in ipairs({{0,0,255,255}, {{0,0},{255,255}}, {}, false, 'Custom', Json.null,
                0/0, math.huge, -math.huge}) do
                local job=w:job('bad-scalar', action); job.params={[key]=value}
                assert(not run:validJob(job))
                if type(value) ~= 'number' then
                    w.queued={job}; w:cycles(1)
                    assert(w:has('transport_failed'))
                end
            end
            assert(#w.executions == 0 and w.results == 0 and w.prepares == 0 and w.writes == 0)
        end)
    end
end
test('prepare and result envelopes preserve full before and identity', function(w)
    w.queued={function() return w:job('apply-1', 'apply') end}
    local before={expected_token='token-1', settings={Exposure2012=0, Nested={amount=2}}}
    w.execute=function(ctx, job)
        local ack=ctx.prepare(job, before); assert(ack.ok and ack.backup_path == '/backup/before.json')
        return {ok=true, code='ok', changed=true}
    end
    w:start(); w:cycles(1)
    assert(w.prepares == 1 and w.results == 1)
    assert(w.calls[#w.calls].payload.result.ok == true)
    for _, call in ipairs(w.calls) do
        if call.route ~= 'poll' then
            local p=call.payload
            assert(p.instance_id == w.instance and p.server_epoch == 'epoch-A' and p.request_id == 'apply-1')
            if call.route == 'prepare' then assert(eq(p.before, before)) end
        end
    end
end)
for _, response in ipairs({{ok=false}, {ok=true}, {ok=true,backup_path=''},
    {ok=1,backup_path='/x'}, {ok=true,backup_path='/x',extra=true}}) do
    test('prepare rejects invalid ACK ' .. Json.encode(response), function(w)
        w.queued={function() return w:job('apply-1', 'apply') end}
        w.respond=function(route) if route == 'prepare' then return w:reply(response) end end
        w.execute=function(ctx, job)
            local ok, err=w.sdk.LrTasks.pcall(function() return ctx.prepare(job, {}) end)
            assert(not ok and err == 'transport_failed', 'fixed transport exception')
            return {ok=false, code='backup_failed', may_have_written=false}
        end
        w:start(); w:cycles(1); assert(w.prepares == 1 and w.results == 1)
        assert(w.calls[#w.calls].payload.result.code == 'backup_failed')
    end)
end
test('ACK loss retries byte-identical result without replay; heartbeat continues', function(w)
    w.queued={function() return w:job() end}
    w.respond=function(route, payload)
        if route == 'result' and w.results < 5 then return nil, {error={name='secret'}} end
        if route == 'poll' and w.polls > 1 then
            return w:reply({protocol=1,server_epoch=w.epoch,job=payload.ready and w:job() or false})
        end
    end
    w:start(); w:cycles(22)
    assert(#w.executions == 1 and w.polls == 22 and w.results >= 5)
    local bodies, times={}, {}
    for _, call in ipairs(w.calls) do
        if call.route == 'result' then bodies[#bodies+1]=call.body; times[#times+1]=call.time end
    end
    for _, body in ipairs(bodies) do assert(body == bodies[1]) end
    assert(times[2]-times[1] == .5 and times[3]-times[2] == 1
        and times[4]-times[3] == 2 and times[5]-times[4] == 5)
end)
test('lost ACK after server done cannot claim queued next job until ACK confirmed', function(w)
    local accepted, ackConfirmed, done, resultBody = 0, false, {}, nil
    w.queued={function() return w:job('one', 'apply') end}
    w.respond=function(route, payload, body)
        if route == 'result' then
            if not done[payload.request_id] then
                done[payload.request_id]=true; accepted=accepted+1
                if payload.request_id == 'one' then
                    -- Python committed the result and released its slot, then MCP queued another job.
                    w.queued[#w.queued+1]=function() return w:job('two', 'apply') end
                    resultBody=body
                end
            end
            if payload.request_id == 'one' then
                assert(body == resultBody, 'result retry must be byte-identical')
                if w.results <= 3 then return nil, {error={name='secret lost ACK'}} end
                ackConfirmed=true
            end
        elseif route == 'poll' and done.one then
            assert(payload.ready == ackConfirmed, 'ready may resume only after confirmed result ACK')
        end
    end
    w:start(); w:cycles(7)
    assert(accepted == 1 and w.results == 3 and #w.executions == 1)
    assert(eq(w.claims, {'one'}) and #w.queued == 1 and w.polls == 7)
    assert(not w:has('inflight_conflict'))
    for _, call in ipairs(w.calls) do
        if call.route == 'poll' then assert(call.payload.ready == (call.time == 100.125)) end
    end
    w:cycles(1)
    assert(ackConfirmed and accepted == 2 and w.results == 5)
    assert(eq(w.claims, {'one','two'}) and #w.executions == 2 and #w.queued == 0)
    assert(not w:has('inflight_conflict'))
end)
test('server violating ready=false halts execution but heartbeat continues after ACK', function(w)
    w.queued={function() return w:job('one') end, function() return w:job('three') end}
    w.respond=function(route, payload)
        if route == 'result' and w.results <= 2 then return nil, {} end
        if route == 'poll' and w.polls == 2 then
            assert(payload.ready == false)
            return w:reply({protocol=1,server_epoch=w.epoch,job=w:job('two')})
        end
    end
    w:start(); w:cycles(5); w.epoch='epoch-B'; w:cycles(1)
    assert(#w.executions == 1 and w.results == 3 and w:has('inflight_conflict') and w.polls == 6)
    assert(#w.queued == 1 and eq(w.claims, {'one'}))
    for _, call in ipairs(w.calls) do
        if call.route == 'poll' and call.time > 100.125 then assert(call.payload.ready == false) end
    end
end)
test('new epoch drops pending, rebuilds executor, retains generation-wide replay guard', function(w)
    w.queued={function() return w:job('one') end, function() return w:job('one') end,
        function() return w:job('two') end}
    w.respond=function(route, payload)
        if route == 'result' and w.results <= 2 then return nil, {} end
        if route == 'poll' and w.polls == 2 then
            assert(payload.ready == false); w.epoch='epoch-B'
        end
    end
    w:start(); w:cycles(4)
    assert(#w.executors == 2 and #w.executions == 2 and w.executions[2].job.request_id == 'two')
    assert(w.executions[2].executor == 2 and w:has('unknown_outcome'))
    local old=0
    for _, call in ipairs(w.calls) do if call.route == 'result' and call.payload.server_epoch == 'epoch-A' then old=old+1 end end
    assert(old == 2, 'old result must never be sent again after epoch observation')
end)
test('new epoch invalidates old executor callbacks', function(w)
    w:start(); w:cycles(1); local old=w.executors[1]
    w.epoch='epoch-B'; w:cycles(1); assert(not old.alive() and w.executors[2].alive())
end)
test('SDK execute exception becomes conservative fixed result and is not replayed', function(w)
    w.queued={function() return w:job('one', 'apply') end, function() return w:job('one', 'apply') end}
    w.throws={execute=true}; w:start(); w:cycles(2)
    assert(#w.executions == 1)
    for _, call in ipairs(w.calls) do
        if call.route == 'result' then
            assert(eq(call.payload.result, {ok=false,code='sdk_error',may_have_written=true}))
        end
    end
end)
test('replay limit stops claiming all actions, logs once and keeps heartbeat across epochs', function(w)
    for i=1,2048 do
        local id=tostring(i); w.queued[#w.queued+1]=function() return w:job(id) end
    end
    w.queued[#w.queued+1]=function() return w:job('read-after-limit', 'snapshot') end
    w.queued[#w.queued+1]=function() return w:job('write-after-limit', 'apply') end
    w:start(); w:cycles(2050); w.epoch='epoch-B'; w:cycles(3)
    assert(#w.executions == 2048 and #w.claims == 2048 and #w.queued == 2 and w.polls == 2053)
    local polls, limits=0,0
    for _, call in ipairs(w.calls) do
        if call.route == 'poll' then
            polls=polls+1; assert(call.payload.ready == (polls <= 2048))
        end
    end
    for _, line in ipairs(w.logs) do if line:find(' replay_limit\n', 1, true) then limits=limits+1 end end
    assert(limits == 1 and not w:has('inflight_conflict'))
    assert(#w.executors == 2, 'heartbeat still observes new epoch at replay limit')
    for _, delay in ipairs(w.sleeps) do assert(delay == .5) end
end)
for _, mode in ipairs({'logOpenError', 'logWriteError', 'logUnavailable'}) do
    test('logging failure is ignored: ' .. mode, function(w)
        w[mode]=true; w:start(); w:cycles(2); assert(w.polls == 2)
    end)
end
test('executor log callback never forwards arbitrary text', function(w)
    w.queued={function() return w:job() end}
    w.execute=function(ctx) ctx.log('raw secret HTTP body'); return {ok=false,code='sdk_error'} end
    w:start(); w:cycles(1); assert(w:has('executor_error'))
end)
for _, convert in ipairs({true, false}) do
    test('Unix milliseconds and object address in instance ID; conversion=' .. tostring(convert), function(w)
        if not convert then w.sdk.LrDate.timeToPosixDate=nil end
        w:start(); w:cycles(1)
        assert(w.instance:match('^978307300125:.*0x%x+:%d+$'), w.instance)
        assert(table.concat(w.logs):find('PALANTIR_BRIDGE 978307300125 ', 1, true))
    end)
end
for _, boundary in ipairs({'context', 'prefs', 'clock', 'new', 'sleep'}) do
    test('unexpected async failure remains log-only: ' .. boundary, function(w)
        w.throws={[boundary]=true}; w:start(); w:cycles(1); assert(#w.logs > 0)
    end)
end
test('init during pending HTTP does not spawn a second task', function(w)
    w.yields={poll=true}; w:start(); assert(w:step() == 'poll')
    w:entry('BridgeInit'); assert(#w.tasks == 1); w:cycles(1); assert(w.polls == 1)
end)
test('disable and explicitly restart after reenable', function(w)
    w:start(); w:cycles(1); w.prefs.bridgeEnabled=false; assert(w:step() == 'dead')
    w.prefs.bridgeEnabled=true; w.bridge.start(); w:cycles(1)
    assert(#w.tasks == 2 and w.polls == 2)
end)
test('outage reconnect eventually executes a waiting job exactly once', function(w)
    w.queued={function() return w:job() end}
    w.respond=function(route) if route == 'poll' and w.polls <= 4 then return nil, {} end end
    w:start(); w:cycles(6); assert(#w.executions == 1 and w.results == 1)
end)
test('old-epoch job cannot use new executor', function(w)
    w:start(); w:cycles(1)
    local job=w:job('stale'); w.epoch='epoch-B'; w.queued={job}
    w:cycles(1); assert(#w.executors == 2 and #w.executions == 0 and w:has('transport_failed'))
end)
test('pending epoch changes are observed during result backoff, not only retry', function(w)
    w.queued={function() return w:job() end}
    w.respond=function(route) if route == 'result' then return nil, {} end end
    w:start(); w:cycles(2); assert(w.results == 2)
    w.epoch='epoch-B'; w:cycles(1)
    assert(w.results == 2 and w:has('unknown_outcome') and #w.executors == 2)
end)
for _, spec in ipairs(badResponses) do
    for _, route in ipairs({'prepare', 'result'}) do
        test(route .. ' enforces strict transport: ' .. spec[1], function(w)
            w.queued={function() return w:job('one', 'apply') end}
            w.respond=function(actual) if actual == route then return spec[2], spec[3] end end
            w.execute=function(ctx, job)
                if route == 'prepare' then
                    local ok, err=w.sdk.LrTasks.pcall(function() return ctx.prepare(job, {}) end)
                    w.rejected = not ok and err == 'transport_failed'
                    return {ok=false, code='backup_failed', may_have_written=false}
                end
                return {ok=true, code='ok'}
            end
            w:start(); w:cycles(2)
            assert(#w.executions == 1)
            if route == 'prepare' then assert(w.rejected and w.prepares == 1)
            else assert(w.results == 2 and w:has('transport_failed')) end
        end)
    end
end
for _, value in ipairs({{}, {ok=false}, {ok=1}, {ok=true,extra=true}}) do
    test('result ACK must be exactly ok=true: ' .. Json.encode(value), function(w)
        w.queued={function() return w:job() end}
        w.respond=function(route) if route == 'result' and w.results < 3 then return w:reply(value) end end
        w:start(); w:cycles(5); assert(#w.executions == 1 and w.results == 3 and w:has('transport_failed'))
    end)
end
for _, mode in ipairs({'nil', 'array', 'cycle', 'oversize'}) do
    test('bad executor output has a fixed conservative result: ' .. mode, function(w)
        w.queued={function() return w:job('one', 'apply') end}
        w.execute=function()
            if mode == 'nil' then return nil elseif mode == 'array' then return Json.array() end
            local value={ok=true,code='ok'}
            if mode == 'cycle' then value.loop=value else value.extra=string.rep('x', 1048577) end
            return value
        end
        w:start(); w:cycles(1)
        local r=w.calls[#w.calls].payload.result
        assert(r.ok == false and r.may_have_written == true)
        assert(r.code == ((mode == 'nil' or mode == 'array') and 'sdk_error' or 'result_invalid'))
    end)
end
for _, value in ipairs({0/0, math.huge, '100'}) do
    test('invalid SDK date is guarded: ' .. tostring(value), function(w)
        w.time=value; w:start(); w:cycles(1); assert(w.polls == 0 and #w.logs > 0)
    end)
end
test('stale module stop must not cancel the new generation', function(w)
    w:start(); w:cycles(1); local old=w.bridge
    w.loaded.Bridge=nil; w:load().start(); w:cycles(1)
    old.stop(); w:cycles(1); assert(w.polls == 3)
end)
test('clock rollback does not strand pending results indefinitely', function(w)
    w.queued={function() return w:job() end}
    w.respond=function(route) if route == 'result' and w.results <= 2 then return nil, {} end end
    w:start(); w:cycles(2); w.time=w.time-3600; w:cycles(12)
    assert(w.results == 3 and #w.executions == 1)
end)
for _, outcome in ipairs({'ok', 'failed', 'throw'}) do
    test('execution completion log refreshes Unix clock after yielding: ' .. outcome, function(w)
        w.queued={function() return w:job('timed', 'apply') end}
        w.execute=function()
            w.sdk.LrTasks.sleep(1.25)
            if outcome == 'throw' then error('raw secret after write') end
            return {ok=outcome == 'ok', code=outcome == 'ok' and 'ok' or 'readback_mismatch'}
        end
        w:start(); w:cycles(2)
        assert(w.results == 1 and #w.executions == 1)
        local code=outcome == 'ok' and 'ok' or outcome == 'failed' and 'readback_mismatch' or 'sdk_error'
        local logs=table.concat(w.logs)
        assert(logs:find('PALANTIR_BRIDGE 978307300125 apply timed started\n', 1, true))
        assert(logs:find('PALANTIR_BRIDGE 978307301375 apply timed ' .. code .. '\n', 1, true))
    end)
end
test('generation cancellation during completion clock cannot send a result', function(w)
    w.queued={function() return w:job('timed', 'apply') end}
    w.execute=function()
        w.yields={clock=true}; return {ok=true,code='ok'}
    end
    w:start(); assert(w:step() == 'clock'); w.bridge.stop()
    assert(w:step() == 'dead' and w.results == 0 and #w.executions == 1)
    assert(not table.concat(w.logs):find(' apply timed ok\n', 1, true))
end)
test('context teardown exception cannot escape task', function(w)
    local call=w.sdk.LrFunctionContext.callWithContext
    w.sdk.LrFunctionContext.callWithContext=function(...)
        call(...); error('raw secret teardown')
    end
    w.prefs.bridgeEnabled=false; w:start(); w:cycles(1); assert(#w.logs > 0)
end)
-- Real transport + worker; only SDK objects/HTTP are simulated. Curves must reach
-- the photo-addressed setter through Run:validJob, prepare and the catalog gate.
local function realPhotoSdk(w, format)
    w:realCommands()
    local cat, source = {}, {localIdentifier=10, data={
        path=format == 'RAW' and '/photos/a.nef' or '/photos/a.jpg', isVirtualCopy=false,
        fileFormat=format, copyName='', virtualCopies={}},
        settings={Exposure2012=0, WhiteBalance='As Shot'}}
    local selected=source
    w.photoWrites={}
    local function photoMethods(p)
        function p:getRawMetadata(key) return self.data[key] end
        function p:getFormattedMetadata(key) return self.data[key] end
        function p:getDevelopSettings() return self.settings end
        function p:applyDevelopSettings(patch)
            w:boundary('applyDevelopSettings')
            assert(w.curveGate and w.prepares == 1 and self == selected and self.data.isVirtualCopy)
            assert(patch.ToneCurveName2012 == 'Custom')
            w.photoWrites[#w.photoWrites+1]=Json.decode(Json.encode(patch))
            w.writes=w.writes+1
            for key, value in pairs(patch) do
                assert(key == 'ToneCurveName2012' or (Params.curvesByName[key] and Params.validateCurve(value)))
                self.settings[key]=clone(value)
            end
        end
    end
    photoMethods(source)
    function cat:getPath() return '/catalog/main.lrcat' end
    function cat:getTargetPhoto() return selected end
    function cat:getTargetPhotos() return {selected} end
    function cat:setSelectedPhotos(p) selected=p end
    function cat:createVirtualCopies(name)
        assert(w.prepares == 1 and not w.curveGate)
        local p={localIdentifier=20, data={path=source.data.path, isVirtualCopy=true,
            fileFormat=format, copyName=name, masterPhoto=source}, settings=clone(source.settings)}
        for key, value in pairs(source.settings) do
            if type(value) == 'table' and value ~= Json.null then
                assert(p.settings[key] ~= value and Json.isArray(p.settings[key]) == Json.isArray(value))
            end
        end
        photoMethods(p); source.data.virtualCopies={p}; return {p}
    end
    function cat:withWriteAccessDo(label, callback, options)
        w:boundary('curveGate')
        assert(label == 'Palantir curves' and options.timeout == 0 and options.asynchronous == false)
        w.curveGate=true; callback(); w.curveGate=false
        return 'executed'
    end
    w.sdk.LrApplication={activeCatalog=function() return cat end}
    w.sdk.LrFileUtils={exists=function() return 'file' end}
    w.sdk.LrApplicationView={getCurrentModuleName=function() return 'develop' end, switchToModule=function() end}
    w.sdk.LrDevelopController={getValue=function(k) return selected.settings[k] end,
        setValue=function(k,v)
            assert(w.prepares == 1 and type(v) == 'number' and not Params.curvesByName[k])
            selected.settings[k]=v; w.writes=w.writes+1
        end}
    return source, function() return selected end
end
local function awaitResult(w, total)
    for _ = 1, 200 do if w.results == total then break end; w:step() end
    assert(w.results == total, 'worker did not post the expected result')
    local call=w.calls[#w.calls]
    assert(call.route == 'result')
    return call.payload.result
end
for _, format in ipairs({'JPG', 'RAW'}) do
  test('real BridgeCommands prepare/result and RAW refusal: ' .. format, function(w)
    local source, getSelected=realPhotoSdk(w, format)
    w.queued={function()
        local job = w:job('snapshot'); job.path = source.data.path; return job
    end}
    w:start()
    for _ = 1, 30 do if w.results == 1 then break end; w:step() end
    assert(w.results == 1 and w.calls[#w.calls].payload.result.ok)
    local snapshot=w.calls[#w.calls].payload.result.snapshot
    local job=w:job('apply', 'apply'); job.expected_token=snapshot.expected_token
    job.path, job.target.path = source.data.path, source.data.path
    w.queued={job}
    for _ = 1, 60 do if w.results == 2 then break end; w:step() end
    assert(w.results == 2)
    local result=w.calls[#w.calls].payload.result
    local selected=getSelected()
    if format == 'RAW' then
        assert(not result.ok and result.code == 'raw_vc_controller_write_blocked')
        assert(result.may_have_written == false and w.prepares == 0 and w.writes == 0)
        assert(selected == source and #source.data.virtualCopies == 0)
        assert(w:has('raw_vc_controller_write_blocked'))
    else
        assert(w.prepares == 1 and w.writes == 1)
        assert(result.ok and result.sdk_verified and result.snapshot.photo_id == '20')
        assert(selected.settings.Exposure2012 == 1)
    end
    assert(source.settings.Exposure2012 == 0)
    w.bridge.stop(); assert(w:step() == 'dead')
  end)
end
local curveCases={}
for i, def in ipairs(Params.curves) do
    curveCases[#curveCases+1]={name=def.name, params={[def.name]={0,0,96,64+i,255,255}}}
    curveCases[#curveCases+1]={name=def.name .. ' same value derives Custom', params={[def.name]={0,0,255,255}}}
end
for _, mode in ipairs({'all four', 'mixed scalar', '64 points'}) do
    local params={}
    for i, def in ipairs(Params.curves) do
        local value={0,0,96.5,60+i,192,60+i,255,255}
        if mode == '64 points' then
            value={}
            for point=0,63 do value[#value+1]=point*255/63; value[#value+1]=point*255/63 end
        end
        params[def.name]=value
    end
    if mode == 'mixed scalar' then params.Exposure2012=1 end
    curveCases[#curveCases+1]={name=mode, params=params}
end
-- The same coordinates are invalid TARGETs above but readable CURRENTs here.
-- Exercise each channel independently and all four together through real poll/worker.
for _, historical in ipairs(invalidCurves) do
    if Params.validateSdkCurve(historical[2]) then
        local all={}
        for i, def in ipairs(Params.curves) do
            local target={0,0,96,64+i,255,255}
            all[def.name]=target
            curveCases[#curveCases+1]={name=def.name .. ' historical ' .. historical[1],
                params={[def.name]=target}, baseline=historical[2]}
        end
        curveCases[#curveCases+1]={name='all four historical ' .. historical[1], params=all, baseline=historical[2]}
    end
end
for _, action in ipairs({'apply', 'work_apply'}) do
    for _, spec in ipairs(curveCases) do
        test('B real poll/worker curve write ' .. action .. ': ' .. spec.name, function(w)
            local source, getSelected=realPhotoSdk(w, 'JPG')
            source.settings.ToneCurveName2012=spec.baseline and 'Historical' or 'Linear'
            source.settings.Nested={untouched={7,8}}
            local unrequested=0
            for _, def in ipairs(Params.curves) do
                source.settings[def.name]=Json.decode(Json.encode(spec.baseline or {0,0,255,255}))
                if spec.params[def.name] == nil then
                    unrequested=unrequested+1
                    if unrequested == 1 then source.settings[def.name]={0,12,200,180,80,40,255,240}
                    elseif unrequested == 2 then source.settings[def.name]=nil end
                end
            end
            local original=Json.decode(Json.encode(source.settings))
            w.queued={function() local job=w:job('before'); job.path=source.data.path; return job end}
            w:start()
            local read=awaitResult(w, 1); assert(read.ok, read.code)
            local snapshot=read.snapshot
            assert(eq(snapshot.settings, original) and eq(snapshot.params, Params.current(original)))
            if spec.baseline then
                for name in pairs(spec.params) do
                    assert(Params.validateSdkCurve(snapshot.params[name]) and not Params.validateCurve(snapshot.params[name]))
                    assert(eq(snapshot.params[name], spec.baseline) and eq(snapshot.settings[name], spec.baseline))
                end
            end
            local job=w:job('curve-write', action)
            job.path, job.target.path=source.data.path, source.data.path
            job.expected_token, job.params=snapshot.expected_token, spec.params
            assert(w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
            w.queued={job}
            local result=awaitResult(w, 2)
            assert(result.ok and result.sdk_verified and result.changed, result.code)
            local selected=getSelected()
            assert(selected ~= source and selected.data.isVirtualCopy and #source.data.virtualCopies == 1)
            assert(w.prepares == 1 and #w.photoWrites == 1)
            assert(w.writes == (spec.params.Exposure2012 and 2 or 1))
            local patch={ToneCurveName2012='Custom'}
            local expected=Json.decode(Json.encode(original)); expected.ToneCurveName2012='Custom'
            for key, value in pairs(spec.params) do
                expected[key]=value
                if Params.curvesByName[key] then patch[key]=value end
            end
            assert(eq(w.photoWrites[1], patch), 'patch must contain only requested channels and Custom')
            assert(eq(selected.settings, expected) and eq(result.snapshot.settings, expected))
            assert(eq(result.snapshot.params, Params.current(expected)) and result.snapshot.photo_id == '20')
            assert(eq(source.settings, original), 'master and historical/missing unrequested channels must remain unchanged')
            for _, call in ipairs(w.calls) do
                if call.route == 'prepare' then assert(eq(call.payload.before, snapshot)) end
            end
            if action == 'work_apply' then
                assert(eq(result.evidence.master.before, original) and eq(result.evidence.master.after, original))
                local written={}
                for _, target in ipairs(result.evidence.write_targets) do
                    assert(target.photo_id == '20' and target.is_virtual_copy)
                    assert(target.operation == (target.key == 'Exposure2012' and 'setValue' or 'applyDevelopSettings'))
                    written[target.key]=true
                end
                for key in pairs(patch) do assert(written[key]) end
            end
            -- A lost ACK or duplicate claim must not repeat the curve setter.
            w.respond=function(route) if route == 'result' then return nil, {} end end
            w.queued={job}; w:cycles(2)
            assert(w.writes == (spec.params.Exposure2012 and 2 or 1) and #w.photoWrites == 1)
            assert(w:has('duplicate_request') and not w:has('transport_failed'))
            w.bridge.stop(); assert(w:step() == 'dead')
        end)
    end
    test('A real poll/worker scalar preserves D31 historical snapshots: ' .. action, function(w)
        local source, getSelected=realPhotoSdk(w, 'JPG')
        source.settings.ToneCurvePV2012={0,0,160,180,80,40,255,255}
        source.settings.ToneCurvePV2012Red={-1,12,254,240}
        source.settings.ToneCurvePV2012Green={12,34}
        source.settings.ToneCurvePV2012Blue=overBudgetCurve
        source.settings.ToneCurveName2012='Historical'
        local original=Json.decode(Json.encode(source.settings))
        w.queued={function() local job=w:job('before'); job.path=source.data.path; return job end}
        w:start()
        local read=awaitResult(w, 1); assert(read.ok, read.code)
        for _, def in ipairs(Params.curves) do
            assert(Params.validateSdkCurve(original[def.name]) and not Params.validateCurve(original[def.name]))
            assert(eq(read.snapshot.params[def.name], original[def.name]))
        end
        local job=w:job('scalar-write', action)
        job.path, job.target.path=source.data.path, source.data.path
        job.expected_token=read.snapshot.expected_token
        w.queued={job}
        local result=awaitResult(w, 2)
        assert(result.ok and result.sdk_verified, result.code)
        local expected=Json.decode(Json.encode(original)); expected.Exposure2012=1
        assert(eq(result.snapshot.settings, expected) and eq(result.snapshot.params, Params.current(expected)))
        assert(eq(getSelected().settings, expected) and eq(source.settings, original))
        assert(w.writes == 1 and #w.photoWrites == 0 and w.prepares == 1)
        assert(not w:has('transport_failed'))
        w.bridge.stop(); assert(w:step() == 'dead')
    end)
end
test('manifest declares lifecycle without reverting user VERSION', function(w)
    local info=dofile(plugin .. 'Info.lua')
    assert(info.LrInitPlugin == 'BridgeInit.lua' and info.LrShutdownPlugin == 'BridgeShutdown.lua')
    assert(info.LrForceInitPlugin == true)
    -- Release numbering is user-owned and may differ between the index and local
    -- packaging work. Lifecycle tests must prove preservation, not require a bump.
    local before=Json.encode(info.VERSION)
    for _, key in ipairs({'major', 'minor', 'revision', 'build'}) do
        assert(type(info.VERSION[key]) == 'number' and info.VERSION[key] >= 0
            and info.VERSION[key] == math.floor(info.VERSION[key]))
    end
    w:start(); w:cycles(2); w.bridge.stop(); w:step()
    assert(Json.encode(dofile(plugin .. 'Info.lua').VERSION) == before)
end)
test('D4 lost ACK retries only result bytes and never replays the new action', function(w)
    w.queued={function() return w:job('sidecar-1', 'sidecar_snapshot') end}
    w.execute=function(_, job)
        assert(job.action == 'sidecar_snapshot')
        return {ok=true, code='ok', may_have_written=false, instance_id=job.instance_id,
            primary_photo_id='10', photos={{catalog_id='/catalog/main.lrcat', photo_id='10',
                path=job.path, is_virtual_copy=false, settings={Nested={value=3}}, metadata_status='unknown'}}}
    end
    w.respond=function(route)
        if route == 'result' and w.results <= 2 then return nil, {} end
    end
    w:start(); w:cycles(12)
    assert(w.results == 3 and #w.executions == 1 and w.prepares == 0 and w.writes == 0)
    local body
    for _, call in ipairs(w.calls) do
        if call.route == 'result' then
            assert(call.payload.result.may_have_written == false)
            if body then assert(body == call.body) end
            body = call.body
        end
    end
    w.queued={w:job('sidecar-1', 'sidecar_snapshot')}; w:cycles(2)
    assert(#w.executions == 1 and w:has('duplicate_request'))
end)
for _, mode in ipairs({'throw', 'huge', 'cycle'}) do
    test('D4 transport fallback never marks writes: ' .. mode, function(w)
        w.queued={function() return w:job('sidecar-1', 'sidecar_snapshot') end}
        w.execute=function()
            if mode == 'throw' then error('private SDK error') end
            local result={ok=true, code='ok'}
            if mode == 'huge' then result.photos=string.rep('x', 1024 * 1024)
            else result.photos=result end
            return result
        end
        w:start(); w:cycles(2)
        assert(w.results == 1 and #w.executions == 1)
        local result=w.calls[2].payload.result
        assert(result.ok == false and result.may_have_written == false)
        assert(result.code == (mode == 'throw' and 'sdk_error' or 'result_invalid'))
    end)
end
for _, action in ipairs({'work_apply', 'work_snapshot'}) do
    test('D5 ACK loss retries exact bytes without replay: ' .. action, function(w)
        w.queued={function() return w:job('d5-1', action) end}
        w.execute=function(ctx, job)
            if action == 'work_apply' then ctx.prepare(job, {settings={Nested={value=3}}}) end
            return {ok=false, code='ownership_lost', may_have_written=false}
        end
        w.respond=function(route) if route == 'result' and w.results <= 2 then return nil, {} end end
        w:start(); w:cycles(8)
        assert(#w.executions == 1 and w.results == 3)
        assert(w.prepares == (action == 'work_apply' and 1 or 0))
        local bytes
        for _, call in ipairs(w.calls) do
            if call.route == 'result' then
                if bytes then assert(bytes == call.body) end
                bytes=call.body
            end
        end
    end)
    for _, mode in ipairs({'throw', 'huge'}) do
        test('D5 transport fallback ' .. action .. ' ' .. mode, function(w)
            w.queued={function() return w:job('d5-1', action) end}
            w.execute=function()
                if mode == 'throw' then error('private SDK error') end
                return {ok=true, code='ok', evidence=string.rep('x', 1048577)}
            end
            w:start(); w:cycles(2)
            assert(#w.executions == 1 and w.results == 1)
            local r=w.calls[2].payload.result
            assert(not r.ok and r.may_have_written == (action == 'work_apply'))
        end)
    end
end
for _, change in ipairs({{version=true}, {version=1.5}, {version=1000000}, {version=-1},
    {mode='start'}, {mode={}}, {session_id='A'}, {session_id='中文'}, {candidate_id='a|b'},
    {candidate_id='a\n'}, {session_id=string.rep('a', 41)}, {extra=1}}) do
    test('D5 transport workflow schema ' .. tostring(count + 1), function(w)
        w.queued={function()
            local j=w:job('d5-1', 'work_apply')
            for k,v in pairs(change) do j.workflow[k]=v end
            return j
        end}
        w:start(); w:cycles(1)
        assert(#w.executions == 0 and w:has('transport_failed'))
    end)
end
for _, code in ipairs({'snapshot_api_unavailable', 'snapshot_probe_failed'}) do
    test('D9 capability failures survive lost ACK without replay: ' .. code, function(w)
        w.queued={function() return w:job('d9-probe', 'snapshot_probe') end}
        w.execute=function(_, job)
            assert(job.target.photo_id == '10')
            return {ok=false, code=code, may_have_written=false, probe={content_verified=false}}
        end
        w.respond=function(route) if route == 'result' and w.results <= 2 then return nil, {} end end
        w:start(); w:cycles(8)
        assert(#w.executions == 1 and w.results == 3 and w.writes == 0 and w.prepares == 0)
        local bytes
        for _, call in ipairs(w.calls) do
            if call.route == 'result' then
                assert(call.payload.result.code == code and call.payload.result.may_have_written == false)
                if bytes then assert(bytes == call.body) end
                bytes=call.body
            end
        end
        assert(w:has(code))
    end)
end
for _, key in ipairs({'params', 'expected_token', 'workflow', 'mask', 'extra', 'target'}) do
    test('D9 transport rejects malformed capability job: ' .. key, function(w)
        w.queued={function()
            local job=w:job('d9-invalid', 'snapshot_probe'); job[key]=key == 'target' and nil or {}
            return job
        end}
        w:start(); w:cycles(2)
        assert(#w.executions == 0 and w.prepares == 0 and w.writes == 0)
    end)
end
-- B1 exercises the production validator through HTTP jobs, never a real SDK mutator.
local function writeProbeJob(w, id, operation)
    local job=w:job(id or 'b1-write', 'snapshot_write_probe')
    job.target={catalog_id='/catalog/main.lrcat', photo_id='10', path=job.path}
    job.capability_request_id='b1-cap'
    job.operation=operation or 'create'
    job.name='PLNT|probe-b1-cap|transport'
    job.call={context='catalog_write', arguments={{kind='name'}, {kind='literal', value=Json.null}}}
    job.selector, job.origin_request_id=Json.null, Json.null
    if job.operation ~= 'create' then
        job.call={context='task', arguments={{kind='snapshot'}}}
        job.selector={return_index=1, entry_path={1}, name_path={'name'}, value_path={'id'}}
        job.origin_request_id='b1-origin'
    end
    job.permit={catalog_id=job.target.catalog_id, allow_roots={'/catalog', '/photos'},
        operations={'create', 'rollback', 'delete'}}
    return job
end

test('B1 sandbox loads only the added pure dependency', function(w)
    w:load(); assert(w.loaded.SnapshotWriteProbe == nil)
    local probe=w.env.require('SnapshotWriteProbe')
    assert(type(probe.validateJob) == 'function' and type(probe.execute) == 'function')
    assert(w.env.require('SnapshotWriteProbe') == probe and #w.imports == 0 and #w.tasks == 0)
    local ok, err=nativePcall(w.env.require, 'NativeMasks')
    assert(not ok and tostring(err):find('unexpected dependency NativeMasks', 1, true))
end)
for _, operation in ipairs({'create', 'rollback', 'delete'}) do
    test('B1 valid snapshot_write_probe job preserves its full envelope: ' .. operation, function(w)
        local expected
        w.queued={function() expected=writeProbeJob(w, nil, operation); return expected end}
        local result={ok=true, code='ok', may_have_written=true}
        w.execute=function(ctx)
            assert(type(ctx.snapshotWriteStarted) == 'function' and ctx.snapshotWritePrepare == nil)
            ctx.snapshotWriteStarted(); w.writes=w.writes+1
            return result
        end
        w:start(); w:cycles(2)
        assert(#w.executions == 1 and eq(w.executions[1].job, expected))
        assert(w.results == 1 and w.writes == 1 and w.prepares == 0)
        assert(eq(w.calls[2].payload, {protocol=1, instance_id=w.instance, server_epoch=w.epoch,
            request_id=expected.request_id, result=result}))
        assert(not w:has('transport_failed'))
    end)
end
for _, key in ipairs({'protocol', 'instance_id', 'server_epoch', 'request_id', 'action', 'path',
    'target', 'capability_request_id', 'operation', 'name', 'call', 'selector', 'origin_request_id'}) do
    test('B1 strict job rejects missing required field: ' .. key, function(w)
        w.queued={function() local job=writeProbeJob(w); job[key]=nil; return job end}
        w:start(); w:cycles(1)
        assert(#w.executions == 0 and w.results == 0 and w.prepares == 0 and w.writes == 0)
        assert(w:has('transport_failed'))
    end)
end
local invalidWriteProbes = {
    {'foreign instance', function(j) j.instance_id='foreign' end},
    {'stale epoch', function(j) j.server_epoch='old' end},
    {'request ID punctuation', function(j) j.request_id='b1.write' end},
    {'capability ID type', function(j) j.capability_request_id=false end},
    {'unknown operation', function(j) j.operation='apply' end},
    {'target path mismatch', function(j) j.target.path='/photos/other.nef' end},
    {'name outside capability prefix', function(j) j.name='PLNT|probe-other|transport' end},
    {'call context', function(j) j.call.context='develop' end},
    {'object instead of arguments array', function(j) j.call.arguments={} end},
    {'literal string argument', function(j) j.call.arguments[2].value='unsafe' end},
    {'snapshot argument for create', function(j) j.call.arguments[1].kind='snapshot' end},
    {'non-null create selector', function(j) j.selector={} end},
    {'invalid origin ID', function(j) j.origin_request_id='bad.origin' end},
    {'null permit', function(j) j.permit=Json.null end},
    {'duplicate permit operation', function(j) j.permit.operations={'create', 'create'} end},
    {'object instead of roots array', function(j) j.permit.allow_roots={} end},
    {'extra target field', function(j) j.target.extra=true end},
    {'extra call field', function(j) j.call.extra=true end},
    {'extra argument field', function(j) j.call.arguments[1].extra=true end},
    {'extra permit field', function(j) j.permit.extra=true end},
}
for _, spec in ipairs(invalidWriteProbes) do
    test('B1 strict job rejects ' .. spec[1], function(w)
        w.queued={function() local job=writeProbeJob(w); spec[2](job); return job end}
        w:start(); w:cycles(1)
        assert(#w.executions == 0 and w.results == 0 and w.prepares == 0 and w.writes == 0)
        assert(w:has('transport_failed'))
    end)
end
for _, key in ipairs({'extra', 'params', 'expected_token', 'workflow', 'mask'}) do
    test('B1 strict job rejects extra top-level field: ' .. key, function(w)
        w.queued={function() local job=writeProbeJob(w); job[key]={}; return job end}
        w:start(); w:cycles(1)
        assert(#w.executions == 0 and w.results == 0 and w.prepares == 0 and w.writes == 0)
        assert(w:has('transport_failed'))
    end)
end
for _, spec in ipairs({
    {'no permit', 'snapshot_write_probe_disabled', function(j) j.permit=nil end},
    {'empty operations', 'snapshot_write_probe_disabled', function(j) j.permit.operations=Json.array() end},
    {'operation not allowed', 'snapshot_write_probe_forbidden', function(j) j.permit.operations={'delete'} end},
    {'wrong catalog', 'snapshot_write_probe_scope_mismatch', function(j) j.permit.catalog_id='/catalog/other.lrcat' end},
    {'no capability gate', 'snapshot_write_probe_gate_required', function() end},
}) do
    test('B1 real executor rejects unauthorized probe before SDK access: ' .. spec[1], function(w)
        w:realCommands()
        local accesses=0
        local blocked={__index=function()
            accesses=accesses+1; error('unexpected probe SDK access')
        end}
        w.sdk.LrApplication=setmetatable({}, blocked)
        w.sdk.LrFileUtils=setmetatable({}, blocked)
        w.queued={function() local job=writeProbeJob(w); spec[3](job); return job end}
        w:start(); w:cycles(2)
        assert(w.results == 1 and w.prepares == 0 and w.writes == 0 and accesses == 0)
        assert(eq(w.calls[2].payload.result, {ok=false, code=spec[2], may_have_written=false}))
        assert(w:has(spec[2]) and not w:has('transport_failed'))
    end)
end
for _, outcome in ipairs({
    {'ok', true, true},
    {'snapshot_write_probe_disabled', false, false},
    {'snapshot_write_probe_forbidden', false, false},
    {'snapshot_write_probe_gate_required', false, false},
    {'snapshot_write_probe_scope_mismatch', false, false},
    {'snapshot_write_probe_failed', false, true},
    {'snapshot_api_unavailable', false, false},
}) do
    test('B1 lost ACK preserves exact result and written flag without reexecution: ' .. outcome[1], function(w)
        local result={ok=outcome[2], code=outcome[1], may_have_written=outcome[3],
            write_probe={content_verified=false, invocation={status='call_error', values=Json.array()}}}
        w.queued={function() return writeProbeJob(w) end}
        w.execute=function(ctx)
            if outcome[3] then ctx.snapshotWriteStarted(); w.writes=w.writes+1 end
            return result
        end
        local bytes
        w.respond=function(route, _, body)
            if route == 'result' then
                bytes=bytes or body
                if w.results <= 2 then return nil, {} end
            end
        end
        w:start(); w:cycles(1)
        local expected=Json.decode(bytes)
        assert(eq(expected.result, result))
        -- Retries must use the cached wire bytes, not reencode this mutable return value.
        result.code='changed_after_send'; result.may_have_written=not outcome[3]
        result.write_probe.invocation.values[1]='changed'
        w:cycles(7)
        assert(#w.executions == 1 and w.results == 3 and w.polls == 8 and w.prepares == 0)
        assert(w.writes == (outcome[3] and 1 or 0) and w:has(outcome[1]))
        local polls, times=0, {}
        for _, call in ipairs(w.calls) do
            if call.route == 'result' then
                assert(call.body == bytes and eq(call.payload, expected))
                times[#times+1]=call.time
            elseif call.route == 'poll' then
                polls=polls+1
                assert(call.payload.ready == (polls == 1 or polls >= 4))
            end
        end
        assert(times[2]-times[1] == .5 and times[3]-times[2] == 1)
    end)
end
for _, written in ipairs({false, true}) do
    for _, mode in ipairs({'throw', 'oversize'}) do
        test('B1 fallback retains actual write-start state: ' .. mode .. ' ' .. tostring(written), function(w)
            w.queued={function() return writeProbeJob(w) end}
            w.execute=function(ctx)
                if written then ctx.snapshotWriteStarted(); w.writes=w.writes+1 end
                if mode == 'throw' then error('raw secret probe error') end
                return {ok=true, code='ok', evidence=string.rep('x', 1048577)}
            end
            w:start(); w:cycles(2)
            assert(#w.executions == 1 and w.results == 1 and w.prepares == 0)
            assert(w.writes == (written and 1 or 0))
            assert(eq(w.calls[2].payload.result, {ok=false,
                code=mode == 'throw' and 'sdk_error' or 'result_invalid', may_have_written=written}))
        end)
    end
    for _, difference in ipairs({'identical', 'name', 'call', 'target', 'action', 'epoch'}) do
        test('B1 repeated request ID compares full job and never reexecutes: ' .. difference .. ' ' .. tostring(written), function(w)
            w.execute=function(ctx)
                if written then ctx.snapshotWriteStarted(); w.writes=w.writes+1 end
                return {ok=false, code='snapshot_write_probe_failed', may_have_written=written}
            end
            w.queued={function() return writeProbeJob(w) end}
            w:start(); w:cycles(1)
            if difference == 'epoch' then w.epoch='epoch-B' end
            local repeated=writeProbeJob(w)
            if difference == 'name' then repeated.name=repeated.name .. '-other'
            elseif difference == 'call' then repeated.call.context='task'
            elseif difference == 'target' then repeated.target.photo_id='11'
            elseif difference == 'action' then repeated=w:job('b1-write', 'snapshot') end
            w.queued={repeated, function() return writeProbeJob(w, 'b1-next') end}
            w.respond=function(route)
                if route == 'result' and w.results == 2 then return nil, {} end
            end
            w:cycles(5)
            local code=difference == 'identical' and 'duplicate_request' or 'invalid_job'
            assert(#w.executions == 1 and w.results == 3 and w.polls == 6 and w.prepares == 0)
            assert(w.writes == (written and 1 or 0) and #w.queued == 1)
            assert(eq(w.claims, {'b1-write', 'b1-write'}) and w:has(code))
            local results, polls=0, 0
            local bytes
            for _, call in ipairs(w.calls) do
                if call.route == 'result' then
                    results=results+1
                    if results > 1 then
                        assert(eq(call.payload, {protocol=1, instance_id=w.instance, server_epoch=w.epoch,
                            request_id='b1-write', result={ok=false, code=code,
                                may_have_written=written and difference~='action'}}))
                        if bytes then assert(call.body == bytes) end
                        bytes=call.body
                    end
                elseif call.route == 'poll' then
                    polls=polls+1; assert(call.payload.ready == (polls <= 2))
                end
            end
        end)
    end
end
-- P7b: action-specific allowlists must not weaken any legacy transport validation.
local function liveReadJob(w, action)
    local job=w:job('p7b-read',action)
    if action=='live_selection' then job.path=nil end
    return job
end
for _, action in ipairs({'live_selection','export_preview'}) do
    for _, key in ipairs({'extra','params','target','expected_token','workflow','mask','directory','output_path',
        'capability_request_id','operation','name','call','selector','origin_request_id','permit'}) do
        test('P7b transport rejects extra key: '..action..' '..key,function(w)
            w:start(); w:cycles(1)
            local job=liveReadJob(w,action); job[key]=Json.null
            assert(not w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
            w.queued={job}; w:cycles(1)
            assert(#w.executions==0 and w.results==0 and w.prepares==0 and w.writes==0)
            assert(w:has('transport_failed'))
        end)
    end
    for _, key in ipairs({'protocol','instance_id','server_epoch','request_id','action'}) do
        test('P7b transport requires field: '..action..' '..key,function(w)
            w:start(); w:cycles(1)
            local job=liveReadJob(w,action); job[key]=nil
            assert(not w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
            w.queued={job}; w:cycles(1); assert(#w.executions==0 and w.results==0)
        end)
    end
    for _, spec in ipairs({{'protocol',2},{'instance_id','foreign'},{'server_epoch','old'},
        {'request_id',''},{'request_id','bad\n'},{'request_id',string.rep('r',257)}}) do
        test('P7b transport rejects malformed common field: '..action..' '..spec[1]..' '..count,function(w)
            w:start(); w:cycles(1)
            local job=liveReadJob(w,action); job[spec[1]]=spec[2]
            assert(not w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
            w.queued={job}; w:cycles(1); assert(#w.executions==0 and w.results==0)
        end)
    end
    test('P7b lost ACK and duplicate never replay read action: '..action,function(w)
        w.queued={function() return liveReadJob(w,action) end}
        w.execute=function(_,job)
            assert(job.action==action)
            return {ok=true,code='ok',may_have_written=false,[action=='live_selection' and 'selection' or 'preview']={read_only=true}}
        end
        w.respond=function(route) if route=='result' and w.results<=2 then return nil,{} end end
        w:start(); w:cycles(8)
        assert(#w.executions==1 and w.results==3 and w.prepares==0 and w.writes==0)
        local body
        for _,call in ipairs(w.calls) do
            if call.route=='result' then
                assert(call.payload.result.may_have_written==false)
                if body then assert(body==call.body) end
                body=call.body
            end
        end
        w.queued={liveReadJob(w,action)}; w:cycles(2)
        assert(#w.executions==1 and w:has('duplicate_request'))
    end)
    for _, mode in ipairs({'throw','huge','cycle'}) do
        test('P7b transport result fallback stays read-only: '..action..' '..mode,function(w)
            w.queued={function() return liveReadJob(w,action) end}
            w.execute=function()
                if mode=='throw' then error('private') end
                local result={ok=true,code='ok'}
                if mode=='huge' then result.data=string.rep('x',1048577) else result.data=result end
                return result
            end
            w:start(); w:cycles(1)
            assert(eq(w.calls[2].payload.result,{ok=false,code=mode=='throw' and 'sdk_error' or 'result_invalid',may_have_written=false}))
        end)
    end
    test('P7b read-only actions cannot invoke prepare: '..action,function(w)
        w.queued={function() return liveReadJob(w,action) end}
        w.execute=function(ctx,job)
            local ok,err=w.sdk.LrTasks.pcall(function() return ctx.prepare(job,{}) end)
            assert(not ok and err=='transport_failed')
            return {ok=false,code='invalid_job',may_have_written=false}
        end
        w:start(); w:cycles(1); assert(w.prepares==0 and w.results==1)
    end)
    test('P7b writer tombstone collision remains read-only: '..action,function(w)
        w.queued={function() return writeProbeJob(w,'p7b-read') end}
        w.execute=function(ctx) ctx.snapshotWriteStarted(); return {ok=true,code='ok',may_have_written=true} end
        w:start(); w:cycles(1)
        w.queued={liveReadJob(w,action)}; w:cycles(1)
        assert(#w.executions==1 and w.results==2)
        assert(eq(w.calls[#w.calls].payload.result,{ok=false,code='invalid_job',may_have_written=false}))
    end)
end
for _, key in ipairs({'path','max_edge'}) do
    test('P7b live transport forbids '..key,function(w)
        w:start(); w:cycles(1)
        local job=liveReadJob(w,'live_selection'); job[key]=key=='path' and '/photos/a.nef' or 1024
        assert(not w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
        w.queued={job}; w:cycles(1); assert(#w.executions==0)
    end)
end
for _, value in ipairs({255,1281,1024.5,'1024',false,true,{},Json.null,0/0,math.huge,-math.huge}) do
    test('P7b preview transport edge rejects '..tostring(value),function(w)
        w:start(); w:cycles(1)
        local job=liveReadJob(w,'export_preview'); job.max_edge=value
        assert(not w.env.PALANTIR_BRIDGE_STATE.current:validJob(job))
        if type(value)~='number' or (value==value and math.abs(value)<math.huge) then
            w.queued={job}; w:cycles(1)
        end
        assert(#w.executions==0 and w.results==0)
    end)
end
for _, value in ipairs({0,256,1024,1280}) do
    test('P7b preview transport edge accepted '..value,function(w)
        w.queued={function()
            local job=liveReadJob(w,'export_preview')
            if value~=0 then job.max_edge=value end
            return job
        end}
        w:start(); w:cycles(1)
        assert(#w.executions==1 and w.results==1 and not w:has('transport_failed'))
    end)
end
for _, action in ipairs({'snapshot','apply','sidecar_snapshot','work_snapshot','work_apply','snapshot_probe'}) do
    test('P7b max_edge remains forbidden for legacy '..action,function(w)
        w.queued={function() local job=w:job('legacy',action); job.max_edge=1024; return job end}
        w:start(); w:cycles(1); assert(#w.executions==0 and w:has('transport_failed'))
    end)
end
for _, code in ipairs({'export_failed','export_too_large','export_cleanup_failed'}) do
    test('P7b export fixed code logging and ACK retry: '..code,function(w)
        w.queued={function() return liveReadJob(w,'export_preview') end}
        w.execute=function() return {ok=false,code=code,may_have_written=false} end
        w.respond=function(route) if route=='result' and w.results<=2 then return nil,{} end end
        w:start(); w:cycles(8)
        assert(w:has(code) and #w.executions==1 and w.results==3 and w.prepares==0)
        local bytes
        for _,call in ipairs(w.calls) do
            if call.route=='result' then
                assert(eq(call.payload.result,{ok=false,code=code,may_have_written=false}))
                if bytes then assert(bytes==call.body) end
                bytes=call.body
            end
        end
    end)
end
test('P7b real live worker through transport preserves existing token',function(w)
    realPhotoSdk(w,'RAW')
    w.queued={function() return w:job('before') end}; w:start()
    local before=awaitResult(w,1).snapshot
    local executor=w.env.PALANTIR_BRIDGE_STATE.current.executor
    local latest,counter=executor.latest,executor.counter
    w.queued={liveReadJob(w,'live_selection')}
    local r=awaitResult(w,2)
    assert(r.ok and r.selection.has_primary and r.selection.primary.photo_id=='10',r.code)
    assert(r.selection.primary.file_format=='RAW' and Json.isArray(r.selection.selected_photos))
    assert(executor.latest==latest and executor.counter==counter and latest.token==before.expected_token)
    assert(w.prepares==0 and w.writes==0)
    w.bridge.stop(); assert(w:step()=='dead')
end)
for _, cancelled in ipairs({false,true}) do
    test('P7b real preview worker transport and cleanup; cancelled='..tostring(cancelled),function(w)
        local source=realPhotoSdk(w,'RAW')
        w.loaded.Jpeg,w.loaded.Base64=require 'Jpeg',require 'Base64'
        local files,dirs,opens,closes,exports,deleted={}, {}, 0,0,0,0
        local directory
        local bytes=string.char(255,216,255,192,0,11,8,0,128,1,0,1,1,17,0,255,217)
        bytes=bytes..string.rep('x',512*1024-#bytes)
        w.sdk.LrUUID={generateUUID=function() return '12345678-1234-4321-8123-123456789abc' end}
        w.sdk.LrPathUtils={getStandardFilePath=function(key) assert(key=='temp'); return '/tmp' end,
            child=function(parent,leaf) return parent..'/'..leaf end,
            parent=function(path) return path:match('^(.*)/[^/]+$') end}
        w.sdk.LrFileUtils={exists=function(path)
            if path==source.data.path then return 'file' end
            return dirs[path] and 'directory' or (files[path] and 'file' or nil)
        end,createAllDirectories=function(path)
            assert(not dirs[path]); directory=path; dirs[path]=true; return true
        end,delete=function(path)
            assert(path==directory); deleted=deleted+1; dirs[path]=nil; files={}
        end}
        w.sdk.LrExportSession=function(args)
            assert(#args.photosToExport==1 and args.photosToExport[1]==source)
            assert(args.exportSettings.LR_export_destinationPathPrefix==directory)
            return {doExportOnCurrentTask=function()
                exports=exports+1; files[directory..'/preview.jpg']=bytes; w:boundary('preview-export')
            end,renditions=function()
                local done=false
                return function()
                    if done then return end; done=true
                    return 1,{waitForRender=function() return true,directory..'/preview.jpg' end}
                end
            end}
        end
        local logOpen=w.env.io.open
        w.env.io.open=function(path,mode)
            if mode=='a' then return logOpen(path,mode) end
            assert(mode=='rb' and path==directory..'/preview.jpg'); opens=opens+1
            return {read=function(_,n) assert(n==512*1024+1); return files[path] end,
                close=function() closes=closes+1; return true end}
        end
        w.queued={function() return w:job('before') end}; w:start()
        local before=awaitResult(w,1).snapshot
        local executor=w.env.PALANTIR_BRIDGE_STATE.current.executor
        local latest,counter=executor.latest,executor.counter
        w.queued={liveReadJob(w,'export_preview')}
        if cancelled then
            w.yields={['preview-export']=true}
            local reached=false
            for _=1,20 do if w:step()=='preview-export' then reached=true; break end end
            assert(reached); w.bridge.stop(); assert(w:step()=='dead')
            assert(w.results==1 and opens==0 and closes==0)
        else
            w.respond=function(route) if route=='result' and w.results<4 then return nil,{} end end
            local r=awaitResult(w,2)
            assert(r.ok and r.preview.size_bytes==512*1024 and r.preview.max_edge==1024 and not r.may_have_written,r.code)
            assert(r.preview.base64==require('Base64').encode(bytes))
            w:cycles(8)
            assert(w.results==4 and opens==1 and closes==1)
            local body
            for _,call in ipairs(w.calls) do
                if call.route=='result' and call.payload.request_id=='p7b-read' then
                    assert(#call.body<1024*1024)
                    if body then assert(body==call.body) end; body=call.body
                end
            end
        end
        assert(exports==1 and deleted==1 and next(files)==nil and next(dirs)==nil)
        assert(executor.latest==latest and executor.counter==counter and latest.token==before.expected_token)
        assert(w.prepares==0 and w.writes==0)
        if not cancelled then w.bridge.stop(); assert(w:step()=='dead') end
    end)
end
for _, stage in ipairs({'targets','sources'}) do
    test('P7b review real live worker rejects filmstrip/source race through transport: '..stage,function(w)
        local source=realPhotoSdk(w,'RAW')
        w.queued={function() return w:job('before') end}; w:start()
        local before=awaitResult(w,1).snapshot
        local executor=w.env.PALANTIR_BRIDGE_STATE.current.executor
        local latest,counter=executor.latest,executor.counter
        local cat=w.sdk.LrApplication.activeCatalog()
        local primary,changed=source,false
        local stranger={localIdentifier=999,getRawMetadata=function() error('must not read filmstrip photo') end,
            getFormattedMetadata=function() error('must not read filmstrip photo') end}
        cat.getTargetPhoto=function() return primary end
        cat.getTargetPhotos=function()
            if stage=='targets' then primary=nil; changed=true; w:boundary('live-race') end
            return changed and {source,stranger} or {source}
        end
        cat.getActiveSources=function()
            if stage=='sources' then primary=nil; changed=true; w:boundary('live-race') end
            return {}
        end
        w.yields={['live-race']=true}
        w.queued={liveReadJob(w,'live_selection')}
        local r=awaitResult(w,2)
        assert(changed and eq(r,{ok=false,code='snapshot_unstable',may_have_written=false}))
        assert(executor.latest==latest and executor.counter==counter and latest.token==before.expected_token)
        assert(w.prepares==0 and w.writes==0)
        w.bridge.stop(); assert(w:step()=='dead')
    end)
end
-- P7b ephemeral receipts may be forgotten after 60s. Only an exact read-result
-- 409 plus a fresh heartbeat may release local pending; no server errors are ACKs.
local expiredRead = {ok=false, code='session_mismatch', may_have_written=true}
local expiredReadBody = Json.encode(expiredRead)
local function resultLogCount(w, id, code)
    local n=0
    for _, line in ipairs(w.logs) do
        if line:find(' result '..id..' '..code..'\n', 1, true) then n=n+1 end
    end
    return n
end
for _, action in ipairs({'live_selection', 'export_preview'}) do
    for _, status in ipairs({409, '409'}) do
        for _, success in ipairs({true, false}) do
            test('P7b expired lost ACK recovers without delivery/replay: '..action..' '..type(status)..' '..tostring(success), function(w)
                local done, accepted, bytes, verified = {}, 0, nil, false
                w.queued={function() return liveReadJob(w, action) end}
                w.execute=function(_, job)
                    return {ok=success, code=success and 'ok' or 'sdk_error', may_have_written=false}
                end
                w.respond=function(route, payload, body)
                    -- Model Python's completed-only TTL, with no renewal on retries.
                    for id, expires in pairs(done) do if w.time >= expires then done[id]=nil end end
                    if route == 'result' and payload.request_id == 'p7b-read' then
                        if not bytes then
                            bytes=body; accepted=accepted+1; done[payload.request_id]=w.time+60
                            w.queued={function() return w:job('next', 'apply') end,
                                function() return liveReadJob(w, action) end}
                            return nil, {error={name='secret lost ACK after commit'}}
                        end
                        assert(body == bytes and payload.server_epoch == 'epoch-A')
                        assert(done[payload.request_id] == nil, 'server must really forget the receipt')
                        return w:reply(expiredRead, status)
                    elseif route == 'poll' and bytes then
                        if not verified then
                            assert(payload.ready == false and w.results == 2)
                            assert(w.env.PALANTIR_BRIDGE_STATE.current.pending ~= nil)
                            verified=true
                        else assert(payload.ready == true) end
                    end
                end
                w:start(); w:cycles(1)
                local run=w.env.PALANTIR_BRIDGE_STATE.current
                local pending, executor=run.pending, run.executor
                assert(pending.action == action and pending.epoch == 'epoch-A' and pending.body == bytes)
                w.time=w.time+61 -- Suspend the worker beyond Python's TTL, without any polls.
                w:cycles(4)
                assert(verified and accepted == 1 and run.pending == nil and run.executor == executor)
                assert(run.serverEpoch == 'epoch-A' and #w.executors == 1 and not run.halted)
                assert(#w.executions == 2 and w.executions[2].job.request_id == 'next' and w.results == 3)
                assert(eq(w.claims, {'p7b-read', 'next', 'p7b-read'}) and w:has('duplicate_request'))
                assert(resultLogCount(w, 'p7b-read', 'unknown_outcome') == 1)
                assert(resultLogCount(w, 'p7b-read', 'ok') == 0 and resultLogCount(w, 'next', 'ok') == 1)
                assert(run.seenCount == 2 and run.seen['p7b-read'] == true and run.maskResult == nil)
                assert(w.prepares == 0 and w.writes == 0)
            end)
        end
    end
    test('P7b mismatch verification observes epoch change normally: '..action, function(w)
        local verify=false
        w.queued={function() return liveReadJob(w, action) end}
        w.respond=function(route, payload)
            if route == 'result' and payload.request_id == 'p7b-read' then
                if w.results == 1 then return nil, {} end
                verify=true; return w:reply(expiredRead, 409)
            elseif route == 'poll' and verify then
                assert(payload.ready == false); verify=false; w.epoch='epoch-B'
            end
        end
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local old=w.executors[1]
        w.queued={function() return liveReadJob(w, action) end, function() return w:job('next') end}
        w.time=w.time+61; w:cycles(3)
        assert(run.pending == nil and run.serverEpoch == 'epoch-B' and #w.executors == 2)
        assert(not old.alive() and w.executors[2].alive() and run.seen['p7b-read'])
        assert(resultLogCount(w, 'p7b-read', 'unknown_outcome') == 1 and resultLogCount(w, 'p7b-read', 'ok') == 0)
        assert(#w.executions == 2 and w.executions[2].job.request_id == 'next' and w.executions[2].executor == 2)
        assert(w.results == 3 and w:has('duplicate_request'))
    end)
    local invalidMismatch = {
        {'200 error is not an ACK', expiredReadBody, {status=200}},
        {'201', expiredReadBody, {status=201}}, {'400', expiredReadBody, {status=400}},
        {'500', expiredReadBody, {status=500}}, {'wrong status type', expiredReadBody, {status=true}},
        {'no headers', expiredReadBody}, {'timeout', nil, {error={name='secret timeout'}}},
        {'409 transport error', expiredReadBody, {status=409, error=false}},
        {'409 Location header', expiredReadBody, {status=409, {field='LOCATION', value='https://evil.test/'}}},
        {'409 Location key', expiredReadBody, {status=409, Location='https://evil.test/'}},
        {'bad JSON', '{', {status=409}}, {'not string', {}, {status=409}},
        {'oversize', expiredReadBody..string.rep(' ', 1048576), {status=409}},
        {'array', '['..expiredReadBody..']', {status=409}}, {'null', 'null', {status=409}},
        {'duplicate key', '{"ok":false,"code":"session_mismatch","may_have_written":true,"may_have_written":true}', {status=409}},
        {'trailing JSON', expiredReadBody..'{}', {status=409}},
        {'409 success is not ACK', '{"ok":true}', {status=409}},
    }
    for _, value in ipairs({false, 1, 0, 'true', 'false', {}, Json.array(), Json.null}) do
        local body=clone(expiredRead); body.may_have_written=value
        invalidMismatch[#invalidMismatch+1]={'may_have_written '..Json.encode(value), Json.encode(body), {status=409}}
    end
    for _, spec in ipairs({{'ok', true}, {'ok', 0}, {'ok', 'false'}, {'code', 'not_claimed'},
        {'code', 'result_conflict'}, {'code', Json.null}, {'extra', true}, {'server_epoch', 'epoch-A'}, {'error', Json.null}}) do
        local body=clone(expiredRead); body[spec[1]]=spec[2]
        invalidMismatch[#invalidMismatch+1]={spec[1]..' '..Json.encode(spec[2]), Json.encode(body), {status=409}}
    end
    for _, key in ipairs({'ok', 'code', 'may_have_written'}) do
        local body=clone(expiredRead); body[key]=nil
        invalidMismatch[#invalidMismatch+1]={'missing '..key, Json.encode(body), {status=409}}
    end
    for _, spec in ipairs(invalidMismatch) do
        test('P7b pending survives untrusted result: '..action..' '..spec[1], function(w)
            w.queued={function() return liveReadJob(w, action) end, function() return w:job('next') end}
            w.respond=function(route) if route == 'result' then return spec[2], spec[3] end end
            w:start(); w:cycles(1)
            local run=w.env.PALANTIR_BRIDGE_STATE.current
            local pending=run.pending
            w.time=w.time+61; w:cycles(2)
            assert(pending and run.pending == pending and pending.action == action and pending.epoch == 'epoch-A')
            assert(w.results == 2 and w.polls == 3 and #w.executions == 1 and #w.queued == 1)
            assert(pending.failures == 2 and not w:has('unknown_outcome') and w:has('transport_failed'))
            for _, call in ipairs(w.calls) do
                if call.route == 'result' then assert(call.body == pending.body)
                elseif call.time > 100.125 then assert(call.payload.ready == false) end
            end
        end)
    end
    local badVerification={}
    for _, spec in ipairs(badResponses) do badVerification[#badVerification+1]=spec end
    badVerification[#badVerification+1]={'409 is not a poll response', expiredReadBody, {status=409}}
    badVerification[#badVerification+1]={'timeout', nil, {error={name='secret timeout'}}}
    badVerification[#badVerification+1]={'job on heartbeat', Json.encode({protocol=1, server_epoch='epoch-A', job={}}), {status=200}}
    for _, spec in ipairs(badVerification) do
        test('P7b mismatch requires valid fresh heartbeat: '..action..' '..spec[1], function(w)
            local verify=false
            w.queued={function() return liveReadJob(w, action) end, function() return w:job('next') end}
            w.respond=function(route, payload)
                if route == 'result' then
                    if w.results == 1 then return nil, {} end
                    verify=true; return w:reply(expiredRead, 409)
                elseif route == 'poll' and verify then
                    assert(payload.ready == false); verify=false
                    return spec[2], spec[3]
                end
            end
            w:start(); w:cycles(1)
            local run=w.env.PALANTIR_BRIDGE_STATE.current
            local pending=run.pending
            w.time=w.time+61; w:cycles(1)
            -- A subsequent healthy ordinary heartbeat must not consume the bad verification.
            assert(run.pending == pending and pending.failures == 2 and run.serverEpoch == 'epoch-A')
            assert(w.results == 2 and w.polls == 3 and #w.executions == 1 and #w.queued == 1)
            assert(not w:has('unknown_outcome') and resultLogCount(w, 'p7b-read', 'ok') == 0)
            w.respond=nil; w:cycles(3)
            assert(run.pending == nil and #w.executions == 2 and w.results == 4)
            assert(resultLogCount(w, 'p7b-read', 'ok') == 1 and not w:has('unknown_outcome'))
        end)
    end
    test('P7b unverified mismatch is not sticky across retries: '..action, function(w)
        local verify=false
        w.queued={function() return liveReadJob(w, action) end, function() return w:job('next') end}
        w.respond=function(route, payload)
            if route == 'result' then
                if w.results == 1 then verify=true; return w:reply(expiredRead, 409) end
                return w:reply(expiredRead, 500)
            elseif route == 'poll' and verify then
                assert(payload.ready == false); verify=false; return nil, {}
            end
        end
        w:start(); w:cycles(8)
        assert(w.env.PALANTIR_BRIDGE_STATE.current.pending and #w.executions == 1)
        assert(w.results == 4 and w.polls == 9 and not w:has('unknown_outcome'))
    end)
    test('P7b stop during mismatch epoch verification gates recovery: '..action, function(w)
        w.queued={function() return liveReadJob(w, action) end}
        w.respond=function(route)
            if route == 'result' then w.yields={poll=true}; return w:reply(expiredRead, 409) end
        end
        w:start(); assert(w:step() == 'poll')
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        assert(run.pending and w.calls[#w.calls].payload.ready == false)
        w.bridge.stop(); assert(w:step() == 'dead')
        assert(w.results == 1 and w.polls == 2 and resultLogCount(w, 'p7b-read', 'unknown_outcome') == 0)
        assert(resultLogCount(w, 'p7b-read', 'ok') == 0)
    end)
    test('P7b recovery never clears an existing replay safety halt: '..action, function(w)
        w.queued={function() return writeProbeJob(w, 'p7b-read') end}
        w:start(); w:cycles(1)
        w.queued={liveReadJob(w, action), function() return w:job('next') end}
        w.respond=function(route) if route == 'result' then return w:reply(expiredRead, 409) end end
        w:cycles(3)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        assert(run.halted and run.pending == nil and #w.executions == 1 and #w.queued == 1)
        assert(run.seenCount == 1 and type(run.seen['p7b-read']) == 'table')
        assert(resultLogCount(w, 'p7b-read', 'unknown_outcome') == 1 and w:has('invalid_job'))
    end)
end
-- Exercise each legacy action through its real validator; result flags (even
-- may_have_written=false) and an executor mutating job.action grant no exemption.
for _, action in ipairs({'snapshot', 'apply', 'sidecar_snapshot', 'work_snapshot', 'work_apply',
    'snapshot_probe', 'snapshot_write_probe', 'snapshot_timing_probe', 'mask_snapshot', 'mask_create', 'mask_update'}) do
    for _, mutate in ipairs({false, true}) do
        test('P7b 409 exemption never applies to original '..action..'; mutate='..tostring(mutate), function(w)
            w.loaded.NativeMasks=require 'NativeMasks'
            w.loaded.SnapshotTimingProbe=require 'SnapshotTimingProbe'
            local new=w.loaded.BridgeCommands.new
            w.loaded.BridgeCommands.new=function(ctx)
                local executor=new(ctx); executor.executeTiming=executor.execute; return executor
            end
            w.queued={function()
                local job=w:job('legacy', action)
                if action == 'snapshot_write_probe' then job=writeProbeJob(w, 'legacy')
                elseif action == 'snapshot_timing_probe' then
                    job.apply=w:job('child-apply', 'apply'); job.create=writeProbeJob(w, 'child-create')
                    job.target=clone(job.apply.target); job.placement='same_task'; job.observation_request_id='observe'
                elseif action == 'mask_create' or action == 'mask_update' then
                    job.expected_token='token-1'; job.params={LocalExposure2012=.25}
                    job.mask=action == 'mask_create' and {type='subject'} or {correction_id='existing'}
                end
                return job
            end, function() return w:job('next') end}
            w.execute=function(_, job)
                if mutate then job.action='live_selection' end
                return {ok=false, code='sdk_error', may_have_written=false}
            end
            w.respond=function(route) if route == 'result' then return w:reply(expiredRead, 409) end end
            w:start(); w:cycles(1)
            local run=w.env.PALANTIR_BRIDGE_STATE.current
            local pending=run.pending
            assert(pending and pending.action == action and pending.epoch == 'epoch-A')
            w.time=w.time+61; w:cycles(2)
            assert(run.pending == pending and w.results == 2 and w.polls == 3 and #w.executions == 1)
            assert(#w.queued == 1 and not w:has('unknown_outcome') and w:has('transport_failed'))
            for _, call in ipairs(w.calls) do
                if call.route == 'result' then assert(call.body == pending.body)
                elseif call.time > 100.125 then assert(call.payload.ready == false) end
            end
        end)
    end
end
for _, mode in ipairs({'no pending argument', 'copied pending', 'wrong body', 'wrong epoch', 'missing epoch', 'poll', 'prepare'}) do
    test('P7b post exception binds route, original pending identity, body and epoch: '..mode, function(w)
        w.queued={function() return liveReadJob(w, 'live_selection') end}
        w.respond=function(route) if route == 'result' then return nil, {} end end
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local pending=run.pending
        local checked, rejected=false, false
        w.hook=function(boundary)
            if boundary ~= 'sleep' or checked then return end
            checked=true
            local arg, route, body=pending, 'result', pending.body
            if mode == 'no pending argument' then arg=nil
            elseif mode == 'copied pending' then arg=clone(pending)
            elseif mode == 'wrong body' then
                local payload=Json.decode(body); payload.request_id='other'; body=Json.encode(payload)
            elseif mode == 'wrong epoch' then pending.epoch='foreign'
            elseif mode == 'missing epoch' then pending.epoch=nil
            elseif mode == 'poll' then route='poll'; body=Json.encode({protocol=1, instance_id=w.instance, ready=false})
            elseif mode == 'prepare' then route='prepare' end
            w.respond=function() return w:reply(expiredRead, 409) end
            local ok, err=w.sdk.LrTasks.pcall(function() return run:post(route, body, arg) end)
            rejected=not ok and err == 'transport_failed'
        end
        w:cycles(1)
        assert(checked and rejected and run:alive() and run.pending == pending)
        assert(#w.executions == 1 and not w:has('unknown_outcome'))
    end)
end
test('P7b repeated expired reads retain bounded seen guard, not result cache', function(w)
    for i=1,2049 do
        local id='read-'..i
        w.queued[#w.queued+1]=function()
            local job=liveReadJob(w, i%2 == 0 and 'export_preview' or 'live_selection'); job.request_id=id; return job
        end
    end
    w.respond=function(route) if route == 'result' then return w:reply(expiredRead, 409) end end
    w:start(); w:cycles(2050)
    local run=w.env.PALANTIR_BRIDGE_STATE.current
    local entries=0
    for _, value in pairs(run.seen) do assert(value == true); entries=entries+1 end
    assert(entries == 2048 and run.seenCount == 2048 and run.halted and w:has('replay_limit'))
    assert(run.pending == nil and run.maskResult == nil and #w.queued == 1)
    assert(#w.executions == 2048 and w.results == 2048 and w.polls == 4098)
    assert(resultLogCount(w, 'read-1', 'unknown_outcome') == 1 and resultLogCount(w, 'read-2048', 'unknown_outcome') == 1)
end)
for _,action in ipairs({'apply','work_apply'}) do
    test('P8 transport admits typed modes and relative WB: '..action,function(w)
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local job=w:job('p8-typed',action)
        job.params={IncrementalTemperature=-100,IncrementalTint=100,ConvertToGrayscale=false,
            LensProfileEnable=1,AutoLateralCA=0,CameraProfile=string.rep('色',200),Exposure2012=.5,
            ToneCurvePV2012={0,0,255,255}}
        assert(run:validJob(job)); w.queued={job}; w:cycles(1)
        assert(#w.executions==1 and eq(w.executions[1].job.params,job.params) and w.results==1)
    end)
    test('P8 invalid typed parameters are rejected before execution: '..action,function(w)
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local badModes={ConvertToGrayscale={0,1,'True','False','true'},LensProfileEnable={false,true,-1,2,.5,'1'},
            AutoLateralCA={false,true,-1,2,1.0000001,'0'},CameraProfile={false,true,0,'',' leading','trailing ',string.rep('x',201)},
            IncrementalTemperature={false,true,'1',-101,101,.5,1.0000001},IncrementalTint={false,true,'1',-101,101,.5}}
        for n=0,31 do badModes.CameraProfile[#badModes.CameraProfile+1]='a'..string.char(n)..'b' end
        badModes.CameraProfile[#badModes.CameraProfile+1]='a'..string.char(127)..'b'
        for name,values in pairs(badModes) do
            for _,value in ipairs({{},Json.null,0/0,math.huge,-math.huge}) do values[#values+1]=value end
            for _,value in ipairs(values) do
                local job=w:job('p8-bad',action); job.params={[name]=value}
                assert(not run:validJob(job),name)
                if type(value)~='number' or Params.finite(value) then
                    w.queued={job}; w:cycles(1)
                    assert(w:has('transport_failed'))
                end
            end
        end
        assert(#w.executions==0 and w.results==0 and w.prepares==0 and w.writes==0)
    end)
    test('P8 transport rejects every mixed WB combination: '..action,function(w)
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        for _,a in ipairs({'Temp','Tint','Temperature'}) do
            for _,r in ipairs({'IncrementalTemperature','IncrementalTint'}) do
                local job=w:job('p8-mixed',action); job.params={[a]=0,[r]=0,Exposure2012=1}
                assert(not run:validJob(job)); w.queued={job}; w:cycles(1)
            end
        end
        assert(#w.executions==0 and w.prepares==0 and w.results==0)
    end)
    test('P8 shared transport budget accepts 64 and refuses 65: '..action,function(w)
        w:start(); w:cycles(1)
        local run=w.env.PALANTIR_BRIDGE_STATE.current
        local job=w:job('p8-budget',action)
        job.params={IncrementalTemperature=1,IncrementalTint=0,ConvertToGrayscale=true,LensProfileEnable=1,
            AutoLateralCA=0,CameraProfile='Adobe Color',ToneCurvePV2012={0,0,255,255}}
        local n=7
        for _,def in ipairs(Params.list) do
            if def.name~='Temp' and def.name~='Tint' and n<64 then job.params[def.name]=def.min; n=n+1 end
        end
        assert(n==64 and run:validJob(job))
        job.params.GrainAmount=1
        assert(not run:validJob(job)); w.queued={job}; w:cycles(1)
        assert(#w.executions==0 and w.prepares==0 and w.results==0)
    end)
end
print(string.format('Bridge: %d tests passed', count))
