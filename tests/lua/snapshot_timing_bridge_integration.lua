-- Persistent JSONL adapter: real Bridge/BridgeCommands/timing/B1, synthetic SDK only.
assert(jit and _VERSION == 'Lua 5.1' and import == nil and _PLUGIN == nil)
local base = arg[0]:match('^(.*[/\\])') or './'
local plugin = base .. '../../plugins/LRDevelopAgent.lrplugin/'
local fixture = assert(loadfile(base .. 'test_bridge.lua'))('fixture')
local Json = fixture.Json
local function clone(value) return Json.decode(Json.encode(value)) end
local function emit(value) io.write(Json.encode(value), '\n'); io.flush() end
local function forbidden() error('host execution forbidden', 0) end
os.execute, io.popen = forbidden, forbidden
package.cpath = ''
local config = Json.decode(assert(io.read('*l')))
local w = fixture.mock()
local oldRequire = w.env.require
w.env.require = function(name)
    if name == 'SnapshotTimingProbe' then
        if not w.loaded[name] then
            local chunk = assert(loadfile(plugin .. name .. '.lua'))
            setfenv(chunk, w.env); w.loaded[name] = chunk()
        end
        return w.loaded[name]
    end
    return oldRequire(name)
end
w:realCommands()
local new = w.loaded.BridgeCommands.new
w.executorCount = 0
w.loaded.BridgeCommands.new = function(ctx)
    w.executorCount = w.executorCount + 1
    w.executor = new(ctx); return w.executor
end
w.taskNames, w.pending, w.lifecycle = {}, {}, Json.array()
w.copies, w.creates, w.sets, w.deletes, w.rollbacks = 0, 0, 0, 0, 0
w.reads = 0
local boundary = w.boundary
function w:boundary(name)
    if name == 'settings' or name == 'listing' or name == 'getValue' then
        self.reads = self.reads + 1
    end
    return boundary(self, name)
end
w.cat = {}
local function photo(id, virtual, name)
    local p = {localIdentifier=id, catalog=w.cat,
        data={path=config.path, isVirtualCopy=virtual, copyName=name or '',
              fileFormat='JPG', virtualCopies={}},
        settings={Exposure2012=0, Temperature=5500, Tint=0, WhiteBalance='As Shot',
                  FullSDK={array=Json.array(), object={}}}, entries=Json.array()}
    for key, value in pairs(config.settings or {}) do p.settings[key] = clone(value) end
    function p:getRawMetadata(k) w:boundary('raw'); return self.data[k] end
    function p:getFormattedMetadata(k) w:boundary('formatted'); return self.data[k] end
    function p:getDevelopSettings() w:boundary('settings'); return clone(self.settings) end
    for _, name in ipairs(w.loaded.BridgeCommands.snapshotProbeMethods) do
        p[name] = function() error('unexpected candidate invocation') end
    end
    for _, name in ipairs(w.loaded.BridgeCommands.snapshotProbeObservations) do
        p[name] = function() error('unexpected observed candidate invocation') end
    end
    function p:getDevelopSnapshots()
        w:boundary('listing')
        if w.listError then error('synthetic private listing failure') end
        return clone(self.entries)
    end
    function p:createDevelopSnapshot(name, ...)
        w:boundary('create'); w.creates = w.creates + 1; w.createCo = coroutine.running()
        if w.createError then error('synthetic private create failure') end
        self.entries[#self.entries + 1] = {name=name, id=w.creates, settings=clone(self.settings)}
        return nil, false, {}, Json.array()
    end
    function p:applyDevelopSnapshot(id)
        w:boundary('rollback'); w.rollbacks = w.rollbacks + 1
        for _, entry in ipairs(self.entries) do
            if entry.id == id then self.settings = clone(entry.settings); return end
        end
        error('unknown synthetic snapshot')
    end
    function p:deleteDevelopSnapshot(id)
        w:boundary('delete'); w.deletes = w.deletes + 1
        for i, entry in ipairs(self.entries) do
            if entry.id == id then table.remove(self.entries, i); return end
        end
        error('unknown synthetic snapshot')
    end
    return p
end
w.source = photo('10', false); w.selected = w.source
function w.cat:getPath() w:boundary('catalog'); return config.catalog end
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
    assert(label == 'Palantir snapshot write probe'); w:boundary('gate'); fn()
end
w.sdk.LrApplication = {activeCatalog=function() return w.cat end}
w.sdk.LrApplicationView = {getCurrentModuleName=function() return 'develop' end,
                          switchToModule=function() end}
w.sdk.LrFileUtils = {exists=function() w:boundary('exists'); return 'file' end,
                    resolveAllAliases=function(path) w:boundary('resolve'); return path end}
w.sdk.LrPathUtils = {standardizePath=function(path) return path end}
w.sdk.LrTasks.execute = function(command)
    assert(command:find('/bin/test ! -L ', 1, true) == 1)
    w:boundary('pathcheck'); return 0 -- Deliberately never execute the host command.
end
w.sdk.LrDevelopController = {
    getValue=function(k) w:boundary('getValue'); return w.selected.settings[k] end,
    setValue=function(k, value)
        w:boundary('setValue'); w.sets = w.sets + 1; w.setterCo = coroutine.running()
        if w.setterError then error('synthetic private setter failure') end
        if w.defer then
            w.pending[coroutine.running()] = w.pending[coroutine.running()] or {}
            w.pending[coroutine.running()][k] = value
        else w.selected.settings[k] = value end
    end,
}
local schedule = w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler
w.sdk.LrTasks.startAsyncTaskWithoutErrorHandler = function(fn, name)
    if name == w.schedulePhase then error('synthetic scheduler failure') end
    schedule(function()
        fn()
        if name:find('PalantirTiming-', 1, true) then
            w.lifecycle[#w.lifecycle+1] = {event='callback_return', name=name}
            coroutine.yield('callback_tail')
        end
    end)
    w.taskNames[#w.tasks] = name
end
w.sdk.LrTasks.yield = function() coroutine.yield('supervise') end
local withContext = w.sdk.LrFunctionContext.callWithContext
w.sdk.LrFunctionContext.callWithContext = function(name, fn)
    if name == 'PalantirTiming-observation' and w.observeError then w.listError = true end
    local result = withContext(name, fn)
    if name:find('PalantirTiming-', 1, true) then
        w.lifecycle[#w.lifecycle+1] = {event='body_return', name=name}
        coroutine.yield('context_tail')
        if name == w.teardownError then error('synthetic teardown failure') end
    end
    return result
end
-- Replace only the SDK HTTP boundary. Exact production-encoded bodies travel
-- through pipes to Python ASGI, including parent prepare and frozen ACK retries.
w.sdk.LrHttp.post = function(url, body, headers, method, timeout)
    assert(method == 'POST' and timeout == 2)
    local route = assert(url:match('/bridge/(%a+)$'))
    local payload = Json.decode(body)
    w.instance = payload.instance_id
    emit({http=route, body=body})
    local reply = Json.decode(assert(io.read('*l')))
    if reply.drop then return nil, {} end
    return reply.body, {status=reply.status}
end
local function keys(value)
    local result = Json.array()
    for key in pairs(value or {}) do result[#result+1] = key end
    table.sort(result); return result
end
local function state()
    local bridgeState = rawget(w.env, 'PALANTIR_BRIDGE_STATE')
    local run = bridgeState and bridgeState.current
    return {copies=w.copies, creates=w.creates, sets=w.sets, deletes=w.deletes,
        rollbacks=w.rollbacks, instance_id=w.instance or Json.null,
        reads=w.reads, executors=w.executorCount,
        generation=bridgeState and bridgeState.generation or Json.null,
        epoch=run and run.serverEpoch or Json.null,
        seen_count=run and run.seenCount or 0,
        same_task=w.createCo ~= nil and w.createCo == w.setterCo,
        entries=w.work and clone(w.work.entries) or Json.array(),
        settings=w.work and clone(w.work.settings) or clone(w.source.settings),
        source_settings=clone(w.source.settings), lifecycle=w.lifecycle,
        capabilities=keys(w.executor and w.executor.snapshotCapabilities),
        origins=keys(w.executor and w.executor.snapshotOrigins)}
end
for line in io.lines() do
    local command = Json.decode(line)
    if command.command == 'start' then w:start()
    elseif command.command == 'step' then
        for i=1,#w.tasks do
            local co = w.tasks[i]
            if coroutine.status(co) ~= 'dead' then
                w:step(i)
                if coroutine.status(co) == 'dead' then
                    for k, value in pairs(w.pending[co] or {}) do w.work.settings[k] = value end
                    w.pending[co] = nil
                    w.lifecycle[#w.lifecycle+1] = {event='dead', name=w.taskNames[i]}
                end
            end
        end
        w.time = w.time + .01
    elseif command.command == 'sdk' then
        local mode = command.mode
        if mode == 'defer' then w.defer = true
        elseif mode == 'setter' then w.setterError = true
        elseif mode == 'create' then w.createError = true
        elseif mode == 'observe' then w.observeError = true
        elseif mode == 'padding' then
            assert(w.work, 'padding requires a real D3-created working copy')
            for _, size in ipairs({command.settings or 0, command.listing or 0}) do
                assert(type(size) == 'number' and size >= 0 and size <= 400000 and size % 1 == 0)
            end
            if command.settings then w.work.settings.Padding = string.rep('x', command.settings) end
            if command.listing then
                assert(#w.work.entries == 0, 'padding must not replace an actual B1 origin')
                w.work.entries[1] = {name='synthetic-existing', id=-1,
                    Padding=string.rep('y', command.listing)}
            end
        elseif mode == 'nonfunction' then
            assert(type(w.work[command.member]) == 'function'); w.work[command.member] = false
        elseif mode == 'teardown' then w.teardownError = 'PalantirTiming-' .. command.phase
        elseif mode == 'schedule' then w.schedulePhase = 'PalantirTiming-' .. command.phase
        else error('unknown SDK mode') end
    elseif command.command == 'state' then
        -- Read-only; do not run another task while an ACK is being retried.
    else error('unknown command') end
    emit({state=state()})
end
if w.bridge then w.bridge.stop() end
