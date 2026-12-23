-- Persistent JSON-line worker for test_snapshot_write_probe_lua.py; never Lightroom.
-- Only SDK behavior is synthetic. BridgeCommands, SnapshotWriteProbe and Json are real.
assert(jit and _VERSION == 'Lua 5.1', 'LuaJIT is required by the yield-safe SDK fixture')
assert(import == nil and _PLUGIN == nil, 'must run outside Lightroom')
local base = (arg[0]:match('^(.*[/\\])') or './')
package.path = base .. '../../plugins/LRDevelopAgent.lrplugin/?.lua'
package.cpath = ''
local fixture = assert(loadfile(base .. 'test_snapshot_write_probe.lua'))('fixture')
local Json = require 'Json'
local kind = assert(arg[1], 'expected raw or tiff')
assert(kind == 'raw' or kind == 'tiff')
local function forbidden() error('host process execution is forbidden in this fixture', 0) end
os.execute, io.popen = forbidden, forbidden
-- Keep the fixture's LrTasks.execute: it records path guards and returns 0,
-- without invoking /bin/test or any other host executable.
local w, initialSettings, executed
executed = 0

local returns = {
    none=function() return end,
    ['nil']=function() return nil end,
    ['false']=function() return false end,
    ['empty-array']=function() return Json.array() end,
    ['empty-object']=function() return {} end,
    many=function() return nil, false, {}, Json.array(), 1.0, 'x', nil, nil end,
    throw=function() error('private SDK mutation exception') end,
}
local failures = {
    gate=function() w.gateError = true end,
    skip=function() w.skipGate = true end,
    double=function() w.doubleGate = true end,
    listing=function() w.listError = true end,
    after=function()
        w.hook = function(event) if event == 'mutation' then w.listError = true end end
    end,
    selection=function()
        w.hook = function(event)
            if event == 'gate:before' then w.target, w.selected = w.other, {w.other} end
        end
    end,
    cancel=function()
        w.hook = function(event) if event == 'gate:before' then w.alive = false end end
    end,
}
local function configure(sdk)
    for key, value in pairs(sdk or {}) do
        if key == 'returns' then
            w.mutate = assert(returns[value], 'unknown SDK return case')
        elseif key == 'failure' then
            assert(failures[value], 'unknown SDK failure case')()
        elseif key == 'unavailable' then
            assert(type(w.source[value]) == 'function', 'unknown SDK member')
            w.source[value] = nil
        else error('unknown SDK fixture option: ' .. tostring(key)) end
    end
end
local function keys(value)
    local out = Json.array()
    for key in pairs(value) do out[#out + 1] = key end
    table.sort(out)
    return out
end
local function state()
    assert(w, 'the first command must execute capability job A')
    local calls = Json.array()
    for _, call in ipairs(w.calls) do
        local types, values = Json.array(), Json.array()
        for i = 1, call.args.n do
            types[i] = type(call.args[i])
            if call.args[i] == nil then values[i] = Json.null
            else values[i] = fixture.clone(call.args[i]) end
        end
        calls[#calls + 1] = {operation=call.operation, argument_count=call.args.n,
            types=types, values=values}
    end
    return {executed=executed, executor_sequence=w.executor.sequence,
        instance_id=w.executor.ctx.instanceId, epoch=w.executor.snapshotEpoch,
        capabilities=keys(w.executor.snapshotCapabilities), origins=keys(w.executor.snapshotOrigins),
        seen=keys(w.executor.snapshotSeen), calls=calls, gates=w.gates,
        entries=fixture.clone(w.entries), events=Json.array(fixture.clone(w.events)),
        path_checks=Json.array(fixture.clone(w.pathChecks)), prepares=w.prepares,
        copies=w.copies, sets=#w.sets, module=w.module, latest_is_nil=w.executor.latest == nil,
        settings=fixture.clone(w.source.settings), initial_settings=initialSettings,
        target={catalog_id=w.catalog.path, photo_id=tostring(w.source.localIdentifier),
            path=w.source.data.path}, file_format=w.source.data.fileFormat}
end
local function execute(command)
    local job = assert(command.job, 'missing claimed job')
    assert(job.action == 'snapshot_probe' or job.action == 'snapshot_write_probe')
    if not w then
        assert(job.action == 'snapshot_probe', 'capability job A must execute first')
        w = fixture.mock(kind)
        -- Map ONCE from the real ASGI job; never replace the offered request or
        -- reset the SDK entries/capability/origin/replay registries between jobs.
        w.source.data.path, w.sourcePath = job.target.path, job.target.path
        w.catalog.path, w.source.localIdentifier = job.target.catalog_id, job.target.photo_id
        w.executor = w:new(job.instance_id)
        initialSettings = fixture.clone(w.source.settings)
    end
    assert(w.executor.ctx.instanceId == job.instance_id, 'unexpected worker generation')
    configure(command.sdk)
    executed = executed + 1
    local result = w:run(w.executor, job)
    -- This exact Lua-encoded envelope is POSTed to the real ASGI result endpoint.
    return {protocol=job.protocol, instance_id=job.instance_id, server_epoch=job.server_epoch,
        request_id=job.request_id, result=result}
end
for line in io.lines() do
    local command = Json.decode(line)
    local response
    if command.command == 'job' then response = execute(command)
    elseif command.command == 'state' then response = state()
    else error('unknown JSON-line command') end
    io.write(Json.encode(response), '\n')
    io.flush()
end
