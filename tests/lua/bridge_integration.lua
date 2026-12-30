-- Runtime-only SDK simulator. Product Bridge/BridgeCommands/Params/Json are unmodified.
-- Run only through the Python bridge/sidecar integration tests (LuaJIT, never Lightroom).
assert(jit and _VERSION == 'Lua 5.1', 'the yield-safe fixture requires LuaJIT')
local root = assert(os.getenv('PALANTIR_INTEGRATION_ROOT'))
local photoPath = assert(os.getenv('PALANTIR_INTEGRATION_PHOTO'))
local port = assert(tonumber(os.getenv('PALANTIR_INTEGRATION_PORT')))
local curl = assert(os.getenv('PALANTIR_INTEGRATION_CURL'))
local workflowCase = os.getenv('PALANTIR_INTEGRATION_WORKFLOW')
local workflowRequestId = os.getenv('PALANTIR_INTEGRATION_WORKFLOW_REQUEST_ID')
if workflowCase and (workflowCase:match('^grow%-') or workflowCase:match('^transport%-')) then
    assert(workflowRequestId and workflowRequestId ~= '', 'workflow injection requires a target request')
end
local maskCase = os.getenv('PALANTIR_INTEGRATION_MASK')
local snapshotProbeCase = os.getenv('PALANTIR_INTEGRATION_SNAPSHOT_PROBE')
local readbackDelay = tonumber(os.getenv('PALANTIR_INTEGRATION_READBACK_DELAY'))
if readbackDelay then
    assert(readbackDelay > 0 and readbackDelay <= 10, 'invalid SDK propagation delay')
    assert(not workflowCase and not maskCase and not snapshotProbeCase
        and not os.getenv('PALANTIR_INTEGRATION_SIDECAR'), 'mixed SDK fixtures')
end
if snapshotProbeCase then
    assert(({available=true, ['missing-two']=true, ['missing-gate']=true})[snapshotProbeCase], 'unknown snapshot probe fixture')
    assert(not workflowCase and not maskCase and not os.getenv('PALANTIR_INTEGRATION_SIDECAR'),
        'mixed SDK fixtures')
end
if maskCase then
    assert(({delayed=true, ['missing-create']=true, ['missing-attach']=true,
        ['missing-read']=true, radial=true, ['geometry-pending']=true, ['readback-clamp']=true})[maskCase], 'unknown mask fixture')
    assert(not workflowCase and not os.getenv('PALANTIR_INTEGRATION_SIDECAR'), 'mixed SDK fixtures')
end
local GROUPS = 'MaskGroupBasedCorrections'
local function full(depth)
    local value = 'leaf'
    for _ = 1, depth do value = {Full=value} end
    return value
end
local sidecarCase = os.getenv('PALANTIR_INTEGRATION_SIDECAR')
local scalarSidecar = sidecarCase == 'scalar-single' or sidecarCase == 'scalar-five'
assert(port > 0 and port <= 65535 and port ~= 8766)
assert(photoPath:sub(1, #root + 1) == root .. '/')
local repository = (arg[0]:match('^(.*[/\\])') or './') .. '../../'
package.path = repository .. 'plugins/LRDevelopAgent.lrplugin/?.lua'
package.cpath = '' -- No native modules, Adobe SDK, or user Lua search paths.
_PLUGIN = {path=root .. '/lua'} -- Product logging must never touch the installed plugin.
local Json = require 'Json'
local function clone(value)
    if not maskCase then return Json.decode(Json.encode(value)) end
    -- SDK memory copies must preserve plain/tagged sequence identity; a JSON
    -- round-trip would spuriously change newly inferred nested SDK tables.
    local function detached(item)
        if type(item) ~= 'table' or item == Json.null then return item end
        local out = Json.isArray(item) and Json.array() or {}
        for key, child in pairs(item) do out[key] = detached(child) end
        return out
    end
    return detached(value)
end
local nativeOpen = io.open
io.open = function(path, mode)
    assert(type(path) == 'string' and path:sub(1, #root + 1) == root .. '/'
        and not path:find('/../', 1, true), 'fixture I/O outside its temporary directory')
    return nativeOpen(path, mode)
end
local function read(path)
    local file = io.open(path, 'rb')
    if not file then return nil end
    local value = file:read('*a'); file:close(); return value
end
local function write(path, value)
    local file = assert(io.open(path, 'wb'))
    assert(file:write(value)); assert(file:close())
end
local function quote(value) return "'" .. value:gsub("'", "'\\''") .. "'" end
local w = {time=1700000000, sequence=0, sets=Json.array(), copies=0,
    reads=Json.array(), sleeps=Json.array(), http=Json.array(), violations=Json.array(),
    reloads=Json.array(), selectionsLog=Json.array(), copiesLog=Json.array(), modulesLog=Json.array(),
    pendingWrites={}, propagated=Json.array(), workflowEvents=Json.array(),
    tasks={}, sdkDepth=0, module=maskCase and 'develop' or 'library', prepareAcks=0, copySerial=0,
    maskCreates=0, maskAttaches=0, maskEvents=Json.array(), maskGates=Json.array(),
    maskYields=Json.array(), maskRevisions=Json.array(), snapshotCalls=Json.array()}
local function seq() w.sequence = w.sequence + 1; return w.sequence end
local function check(condition, message)
    if not condition then
        w.violations[#w.violations + 1] = message
        error(message, 0)
    end
end
local function asyncSDK()
    check(coroutine.running() ~= nil and w.sdkDepth > 0, 'SDK work outside async pcall')
end
local function maskGroup(id)
    return {CorrectionSyncID=id, CorrectionName='Existing mask', LocalExposure2012=.1,
        Unknown={keep={false, 'opaque', Json.null}, empty=Json.array()},
        CorrectionMasks={{What='Mask/Image', MaskID='component-' .. id,
            MaskDigest='digest-' .. id, WholeImageArea={0, 0, 1, 1}, MaskActive=true,
            ErrorReason=0, UnknownMask={keep='complete'}}}}
end
local function maskTarget(p)
    asyncSDK()
    check(w.module == 'develop' and w.current == p and #w.selected == 1 and w.selected[1] == p,
        'invalid mask selection/module')
    check(p ~= w.master and p.data.isVirtualCopy, 'mask master write attempted')
    check(w.prepareAcks > 0, 'mask write before durable backup ACK')
end
local function advanceInference()
    local inference = w.inference
    if not inference or w.time + .000001 < inference.started + (inference.stage + 1) * .1 then return end
    local p, stage = inference.photo, inference.stage + 1
    check(p ~= w.master and p.data.isVirtualCopy, 'inference must target its captured copy')
    if stage == 1 then
        local group = maskGroup(inference.id)
        group.CorrectionMasks[1].MaskDigest, group.CorrectionMasks[1].WholeImageArea = nil, nil
        table.insert(p.settings[GROUPS], group)
    else
        local component = p.settings[GROUPS][#p.settings[GROUPS]].CorrectionMasks[1]
        component.MaskDigest = stage == 2 and 'inference-draft' or 'inference-complete'
        component.WholeImageArea = {0, 0, 1, 1}
    end
    p.data.editCount, p.data.lastEditTime = p.data.editCount + 1, w.time
    w.maskEvents[#w.maskEvents + 1] = {seq=seq(), time=w.time, stage=stage,
        photo_id=p.localIdentifier, settings=clone(p.settings),
        editCount=p.data.editCount, lastEditTime=p.data.lastEditTime}
    inference.stage = stage
    if stage == 3 then w.inference = nil end
end
local initial = {
    Exposure2012=0, Contrast2012=0, Highlights2012=0, Shadows2012=0,
    Whites2012=0, Blacks2012=0, Clarity2012=0, Sharpness=25,
    Vibrance=0, Saturation=0, Texture=0, WhiteBalance='As Shot', ProcessVersion='15.4',
    Nested={masks={{amount=7, enabled=true, points={0, .5, 1}}}, label='fixture only'},
    ToneCurvePV2012={{0, 0}, {128, 120}, {255, 255}},
}
-- Explicit synthetic scalar scope, not a claim about real LR's full settings.
-- The original rich fixture remains the default and must still be rejected by D4.
if scalarSidecar then initial.Nested, initial.ToneCurvePV2012 = nil, nil end
if maskCase then
    initial[GROUPS] = {maskGroup('existing-1')}
    initial.Null, initial.Empty = Json.null, Json.array()
end
local catalog = {path=root .. '/dummy.lrcat'}
local format = assert(photoPath:match('%.([A-Za-z0-9]+)$')):upper()
if format == 'NEF' or format == 'CR3' or format == 'DNG' then
    initial.Temperature, initial.Tint = 5500, 10
else
    assert(format == 'JPG')
    initial.IncrementalTemperature, initial.IncrementalTint = 12, -4
end
local function photo(id, virtual, name, settings)
    local p = {catalog=catalog, localIdentifier=id, settings=clone(settings), data={path=photoPath,
        uuid='fixture-' .. id, isVirtualCopy=virtual, copyName=name,
        fileFormat=format == 'DNG' and 'DNG' or format ~= 'JPG' and 'RAW' or 'JPEG',
        lastEditTime=1700000000,
        editCount=7, virtualCopies={}}}
    function p:getRawMetadata(key)
        asyncSDK()
        if key == 'metadataStatus' and sidecarCase == 'throw' then error('mock metadata unavailable') end
        if maskCase and (key == 'lastEditTime' or key == 'editCount') then
            w.maskRevisions[#w.maskRevisions + 1] = {seq=seq(), time=w.time,
                photo_id=self.localIdentifier, key=key, value=self.data[key]}
        end
        return self.data[key]
    end
    function p:getFormattedMetadata(key) asyncSDK(); return self.data[key] end
    function p:setRawMetadata(key, value)
        asyncSDK()
        check(w.sealing and self.data.isVirtualCopy and self ~= w.master, 'invalid metadata write')
        check(key == 'copyName', 'unexpected metadata key')
        w.sets[#w.sets + 1] = {seq=seq(), key=key, value=value,
            photo_id=self.localIdentifier, operation='setRawMetadata'}
        self.data[key] = value
    end
    function p:getDevelopSettings()
        asyncSDK()
        if w.inference and w.inference.photo == self then
            -- Simulate a yielding SDK getter while background AI work updates the
            -- same SDK-owned table/revision. No product function/frame is patched.
            w.maskYields[#w.maskYields + 1] = {seq=seq(), time=w.time, seconds=.05,
                photo_id=self.localIdentifier, editCount=self.data.editCount}
            coroutine.yield(.05)
        end
        w.reads[#w.reads + 1] = {seq=seq(), time=w.time, photo_id=self.localIdentifier,
            settings=clone(self.settings), lastEditTime=self.data.lastEditTime,
            editCount=self.data.editCount}
        -- Deliberately return the shared nested SDK table, not a ready-made snapshot.
        return self.settings
    end
    if maskCase and maskCase ~= 'missing-attach' then
        function p:applyDevelopSettings(settings)
            maskTarget(self)
            check(w.maskGate == true, 'mask attachment outside write gate')
            check(type(settings) == 'table' and next(settings) == GROUPS
                and next(settings, GROUPS) == nil, 'only mask group patch allowed')
            check(type(settings[GROUPS]) == 'table' and settings[GROUPS] ~= self.settings[GROUPS],
                'mask patch must be detached from SDK storage')
            local applied = clone(settings[GROUPS])
            if maskCase == 'readback-clamp' then
                for i, group in ipairs(applied) do
                    if group.LocalExposure2012 ~= self.settings[GROUPS][i].LocalExposure2012 then
                        group.LocalExposure2012 = .2
                    end
                end
            end
            w.maskAttaches = w.maskAttaches + 1
            w.sets[#w.sets + 1] = {seq=seq(), time=w.time, key=GROUPS,
                value=clone(settings[GROUPS]), applied=clone(applied),
                operation='applyDevelopSettings', photo_id=self.localIdentifier, is_virtual_copy=true}
            self.settings[GROUPS] = applied -- Copy input, never retain a caller-owned nested table.
            self.data.editCount, self.data.lastEditTime = self.data.editCount + 1, w.time
        end
    end
    if maskCase == 'missing-read' then p.getDevelopSettings = nil end
    if snapshotProbeCase then
        -- Capability lookup sees actual Lua functions, not a fabricated probe reply.
        for _, name in ipairs({'createDevelopSnapshot', 'getDevelopSnapshots', 'applyDevelopSnapshot',
            'deleteDevelopSnapshot', 'copySettingsForSnapshot', 'snapshotName'}) do
            p[name] = function(self, ...)
                w.snapshotCalls[#w.snapshotCalls + 1] = {seq=seq(), name=name,
                    photo_id=id, argument_count=select('#', ...)}
                check(name == 'getDevelopSnapshots', 'forbidden snapshot candidate call: ' .. name)
                asyncSDK()
                check(self == p and p == w.current, 'snapshot getter must target the selected photo')
                check(select('#', ...) == 0, 'snapshot getter takes no explicit arguments')
                return {} -- One plain SDK table, not no returns, nil, or a tagged JSON array.
            end
        end
        if snapshotProbeCase == 'missing-two' then
            p.copySettingsForSnapshot, p.snapshotName = nil, nil
        end
        if snapshotProbeCase == 'missing-gate' then
            p.createDevelopSnapshot = nil
        end
    end
    return p
end
local function describe(p)
    return {photo_id=p.localIdentifier, path=p.data.path, settings=clone(p.settings),
        is_virtual_copy=p.data.isVirtualCopy, copy_name=p.data.copyName,
        lastEditTime=p.data.lastEditTime, editCount=p.data.editCount}
end
local function describeCopies()
    local copies = Json.array()
    for _, p in ipairs(w.master.data.virtualCopies) do copies[#copies + 1] = describe(p) end
    return copies
end
local saved = read(root .. '/catalog-state.json')
if saved then
    -- Persist ONLY the simulated catalog. No Bridge tokens, seen IDs, pending ACKs,
    -- or executor ownership survive this real Lua subprocess restart.
    saved = Json.decode(saved)
    check(saved.version == 1 and saved.format == format, 'invalid mock catalog checkpoint')
    local function restore(value)
        check(value.path == photoPath, 'checkpoint refers to a different photo')
        local p = photo(value.photo_id, value.is_virtual_copy, value.copy_name, value.settings)
        p.data.lastEditTime, p.data.editCount = value.lastEditTime, value.editCount
        return p
    end
    w.master = restore(saved.master)
    check(not w.master.data.isVirtualCopy, 'checkpoint master must not be virtual')
    local photos = {[w.master.localIdentifier]=w.master}
    for _, value in ipairs(saved.work_copies) do
        local p = restore(value)
        check(p.data.isVirtualCopy and not photos[p.localIdentifier], 'invalid saved copy identity')
        p.data.masterPhoto = w.master
        photos[p.localIdentifier] = p
        table.insert(w.master.data.virtualCopies, p)
    end
    w.current = assert(photos[saved.current_id], 'saved selection is missing')
    w.copySerial, w.module, w.time = saved.copy_serial, saved.module, saved.time + .001
else
    w.master = photo('master-1', false, '', initial)
    w.current = w.master
end
if workflowCase == '400k' then w.master.settings.Full = string.rep('x', 400000)
elseif workflowCase == 'depth36' then w.master.settings.Full = full(36)
elseif workflowCase == 'depth35' then w.master.settings.Full = full(35)
elseif workflowCase == 'master-bytes' or workflowCase == 'master-depth' then
    local p = photo('existing-copy', true, 'ordinary', initial)
    p.data.masterPhoto = w.master
    w.master.data.virtualCopies, w.current = {p}, p
    w.master.settings.Full = workflowCase == 'master-bytes' and string.rep('x', 600000) or full(36)
end
w.selected = {w.current}
w.initialMaster, w.initialCurrent = describe(w.master), describe(w.current)
w.initialCopies = describeCopies()
local fixturePaths = {[photoPath]=true}
if sidecarCase and sidecarCase ~= 'scalar-single' then
    for i = 2, 5 do
        local p = photo('master-' .. i, false, '', initial)
        p.data.path = root .. '/photos/selected-' .. i .. '.CR3'
        fixturePaths[p.data.path] = true
        if scalarSidecar then p.settings.Exposure2012 = i / 10
        else p.settings.Nested.label = 'selected-' .. i end
        if sidecarCase ~= 'nil' then p.data.metadataStatus = 'opaque fixture status' end
        w.selected[i] = p
    end
    if sidecarCase == 'virtual' then w.selected[5].data.isVirtualCopy = true end
    if sidecarCase == 'format' then w.selected[5].data.fileFormat = 'JPEG' end
    if sidecarCase == 'outside' then
        w.selected[5].data.path = root .. '/outside.CR3'
        fixturePaths[root .. '/outside.CR3'] = true
    end
end
local initialSelection = Json.array()
for _, p in ipairs(w.selected) do initialSelection[#initialSelection + 1] = describe(p) end
local function reloadSidecars()
    if not scalarSidecar or read(root .. '/menu-reload') == nil then return end
    -- This marker represents ONLY the mocked menu click. Read the real committed
    -- files in Lua; Python never supplies catalog settings or fabricated SDK replies.
    local loaded = {}
    for i, p in ipairs(w.selected) do
        local path = p.data.path:gsub('%.[^.]+$', '.xmp')
        local settings = require('Xmp').parse(assert(read(path), 'missing fixture sidecar'))
        for _, value in pairs(settings) do
            check(type(value) == 'number' or type(value) == 'string', 'non-scalar fixture reload')
        end
        if settings.ProcessVersion ~= nil then settings.ProcessVersion = tostring(settings.ProcessVersion) end
        loaded[i] = settings
    end
    local event = {seq=seq(), photos=Json.array()}
    for i, p in ipairs(w.selected) do
        p.settings = loaded[i]
        p.data.editCount, p.data.lastEditTime = p.data.editCount + 1, w.time
        event.photos[#event.photos + 1] = describe(p)
    end
    w.reloads[#w.reloads + 1] = event
    assert(os.remove(root .. '/menu-reload'))
end
function catalog:getPath() asyncSDK(); return self.path end
function catalog:getTargetPhoto() asyncSDK(); reloadSidecars(); return w.current end
function catalog:getTargetPhotos() asyncSDK(); return w.selected end
function catalog:setSelectedPhotos(p, extra)
    asyncSDK(); check(not sidecarCase, 'sidecar must not select')
    w.selections = (w.selections or 0) + 1
    w.selectionsLog[#w.selectionsLog + 1] = {seq=seq(), photo_id=p.localIdentifier}
    check(type(extra) == 'table' and next(extra) == nil, 'additional selection must be empty')
    w.current, w.selected = p, {p}
end
function catalog:createVirtualCopies(name)
    asyncSDK(); check(not sidecarCase, 'sidecar must not create copies')
    check(w.prepareAcks > 0, 'copy creation before durable backup ACK')
    check(#w.selected == 1 and w.selected[1] == w.current, 'ambiguous selection')
    check(name:match('^Palantir Work ') ~= nil or name:match('^PLNT|') ~= nil, 'unnamed working copy')
    w.copies, w.copySerial = w.copies + 1, w.copySerial + 1
    local p = photo('work-' .. w.copySerial, true, name, w.current.settings)
    p.data.editCount, p.data.lastEditTime = w.current.data.editCount, w.current.data.lastEditTime
    p.data.masterPhoto = w.master
    table.insert(w.master.data.virtualCopies, p)
    w.current, w.selected = p, {p}
    w.copiesLog[#w.copiesLog + 1] = {seq=seq(), photo_id=p.localIdentifier}
    return {p}
end
function catalog:withWriteAccessDo(label, callback)
    asyncSDK()
    if maskCase and label == 'Palantir native mask adjustment' then
        maskTarget(w.current)
        check(not w.maskGate and not w.sealing, 'nested mask write gate')
        local gate = {seq=seq(), time=w.time, photo_id=w.current.localIdentifier, label=label}
        w.maskGates[#w.maskGates + 1] = gate
        w.maskGate = true
        local ok, failure = pcall(callback) -- LuaJIT keeps SDK callback yields legal.
        w.maskGate = false
        gate.exit_seq, gate.ok = seq(), ok
        if not ok then error(failure, 0) end
        return
    end
    check(label == 'Palantir seal version' and not w.sealing, 'unexpected catalog write gate')
    w.sealing = true
    callback()
    w.sealing = false
end
function catalog:findPhotoByPath() check(false, 'unexpected catalog search') end
function catalog:setViewFilter() check(false, 'unexpected filter mutation') end
local function post(url, body, headers, method, timeout)
    asyncSDK()
    local prefix = 'http://127.0.0.1:' .. port .. '/bridge/'
    check(url:sub(1, #prefix) == prefix, 'non-fixture HTTP destination')
    local route = url:sub(#prefix + 1)
    check(route == 'poll' or route == 'prepare' or route == 'result', 'unexpected HTTP route')
    check(method == 'POST' and timeout == 2, 'unexpected LrHttp options')
    local args = {quote(curl), '--disable', '--silent', '--show-error', '--noproxy', "'*'",
        '--proto', "'=http'", '--max-redirs', '0', '--connect-timeout', '1', '--max-time', '2',
        '--request', 'POST'}
    for _, header in ipairs(headers) do
        args[#args + 1] = '--header'; args[#args + 1] = quote(header.field .. ': ' .. header.value)
    end
    local base = root .. '/lua/http-'
    local files = {base .. 'request.json', base .. 'response.json', base .. 'status', base .. 'stderr'}
    write(files[1], body)
    args[#args + 1] = '--data-binary ' .. quote('@' .. files[1])
    args[#args + 1] = '--output ' .. quote(files[2])
    args[#args + 1] = "--write-out '%{http_code}' " .. quote(url)
    args[#args + 1] = '> ' .. quote(files[3]) .. ' 2> ' .. quote(files[4])
    local entry = {seq=seq(), time=w.time, route=route, request=Json.decode(body), body=body}
    local exit = os.execute(table.concat(args, ' '))
    local response, status, stderr = read(files[2]) or '', tonumber(read(files[3])), read(files[4])
    entry.status, entry.response, entry.stderr = status or 0, response, stderr or ''
    w.http[#w.http + 1] = entry
    for _, path in ipairs(files) do os.remove(path) end
    if exit ~= 0 then return nil, {error='fixture curl failed', status=status} end
    if route == 'prepare' and status == 200 and Json.decode(response).ok == true then
        w.prepareAcks = w.prepareAcks + 1
    end
    if route == 'poll' and status == 200 then
        local job = Json.decode(response).job
        if type(job) == 'table' then w.activeRequestId = job.request_id end
    elseif route == 'result' and status == 200 then
        w.activeRequestId = nil
    end
    return response, {status=status}
end
local tasks = {canYield=function() return coroutine.running() ~= nil end}
function tasks.pcall(fn, ...)
    w.sdkDepth = w.sdkDepth + 1
    local result = {pcall(fn, ...)} -- LuaJIT's pcall supports coroutine yields (Lua 5.1 API).
    w.sdkDepth = w.sdkDepth - 1
    return unpack(result)
end
function tasks.sleep(seconds)
    asyncSDK()
    w.sleeps[#w.sleeps + 1] = {seq=seq(), time=w.time, seconds=seconds}
    if seconds == .05 and not w.drifted then
        if sidecarCase == 'selection' then table.remove(w.selected)
        elseif sidecarCase == 'catalog' then catalog.path = root .. '/changed.lrcat'
        elseif sidecarCase == 'settings' then w.selected[5].settings.Nested.label = 'changed' end
        w.drifted = true
    end
    coroutine.yield(seconds)
end
function tasks.startAsyncTaskWithoutErrorHandler(fn)
    w.tasks[#w.tasks + 1] = coroutine.create(fn) -- Bridge.start only schedules; driver pumps.
end
local sdk = {
    LrTasks=tasks, LrHttp={post=post},
    LrFunctionContext={callWithContext=function(_, fn) return fn({}) end},
    LrPrefs={prefsForPlugin=function() asyncSDK(); return {bridgeEnabled=true, bridgePort=port} end},
    LrDate={currentTime=function() asyncSDK(); return w.time end,
        timeToPosixDate=function(value) asyncSDK(); return value end},
    LrApplication={activeCatalog=function() asyncSDK(); return catalog end},
    LrFileUtils={exists=function(path)
        asyncSDK(); check(fixturePaths[path], 'user photo access')
        local file = io.open(path, 'rb')
        if file then file:close(); return 'file' end
    end},
    LrApplicationView={getCurrentModuleName=function() asyncSDK(); return w.module end,
        switchToModule=function(name)
            asyncSDK(); check(not sidecarCase, 'sidecar must not switch modules')
            check(name == 'develop', 'unexpected module'); w.module = name
            w.modulesLog[#w.modulesLog + 1] = {seq=seq(), module=name}
        end},
    LrDevelopController={getValue=function(key)
        asyncSDK(); check(w.module == 'develop' and key ~= 'Temp', 'invalid controller read')
        return w.current.settings[key]
    end, setValue=function(key, value)
        asyncSDK()
        check(not sidecarCase, 'sidecar must not write settings')
        check(not maskCase, 'native masks must not use global setters')
        check(w.module == 'develop' and #w.selected == 1 and w.selected[1] == w.current,
            'invalid write selection/module')
        check(w.current ~= w.master and w.current.data.isVirtualCopy, 'master write attempted')
        check(key ~= 'Temp' and type(value) == 'number', 'invalid SDK parameter')
        w.sets[#w.sets + 1] = {seq=seq(), time=w.time, key=key, value=value,
            photo_id=w.current.localIdentifier}
        if readbackDelay then
            -- Delay only SDK-owned settings propagation. Never patch the product
            -- executor, scheduler, deadline, result, or ownership registry.
            w.pendingWrites[#w.pendingWrites + 1] = {photo=w.current, key=key, value=value,
                due=w.time + readbackDelay}
            return
        end
        w.current.settings[key] = value
        if key == 'Temperature' or key == 'Tint' then w.current.settings.WhiteBalance = 'Custom' end
        w.current.data.editCount = w.current.data.editCount + 1
        w.current.data.lastEditTime = w.time
        if workflowCase and workflowCase:match('^grow%-') and w.activeRequestId == workflowRequestId then
            if workflowCase == 'grow-bytes' then w.current.settings.Full = string.rep('x', 1100000)
            elseif workflowCase == 'grow-depth' then w.current.settings.Full = full(37)
            elseif workflowCase == 'grow-bounded' then w.current.settings.Full = string.rep('x', 8192)
            elseif workflowCase == 'grow-master' then w.master.settings.Full = string.rep('x', 1100000)
            else check(false, 'unknown SDK growth case') end
            w.workflowEvents[#w.workflowEvents + 1] = {seq=seq(), case=workflowCase, phase='setter',
                request_id=w.activeRequestId, photo_id=w.current.localIdentifier}
        end
    end},
}
if maskCase then
    sdk.LrApplication.versionString = function() asyncSDK(); return '15.0 integration mock' end
    if maskCase ~= 'missing-create' then
        sdk.LrDevelopController.createNewMask = function(...)
            check(select('#', ...) == 2, 'exactly two create arguments, never invented geometry')
            local kind, subtype = ...
            maskTarget(w.current)
            check(not w.maskGate and not w.inference, 'overlapping mask creation')
            local aiTypes = {subject=true, sky=true, background=true, objects=true, people=true, landscape=true}
            check((kind == 'aiSelection' and aiTypes[subtype])
                or (kind == 'radialGradient' and subtype == nil), 'unexpected mask SDK arguments')
            w.maskCreates = w.maskCreates + 1
            w.sets[#w.sets + 1] = {seq=seq(), time=w.time, operation='createNewMask',
                key=subtype or 'radial', kind=kind, subtype=subtype,
                photo_id=w.current.localIdentifier, is_virtual_copy=true, argument_count=select('#', ...)}
            if kind == 'aiSelection' and maskCase ~= 'geometry-pending' then
                w.inference = {photo=w.current, id='inference-' .. w.maskCreates, stage=0, started=w.time}
            end
            -- Interactive radial selection opens a tool only; no group or geometry
            -- is fabricated. AI returns nil too, and completes only on later yields.
            return nil
        end
    end
end
_G.import = function(name)
    check(sdk[name] ~= nil, 'unsupported SDK namespace: ' .. name)
    return sdk[name]
end
if workflowCase == 'transport-depth' or workflowCase == 'transport-bytes' then
    -- Exercise transport's independent last line of defense with a broken executor
    -- error payload. No product encoder/HTTP response is stubbed or loosened.
    local Commands = require 'BridgeCommands'
    local new = Commands.new
    Commands.new = function(ctx)
        local executor = new(ctx)
        local execute = executor.execute
        executor.execute = function(self, job)
            local result = execute(self, job)
            if job.action == 'work_apply' and job.request_id == workflowRequestId then
                check(result.ok and result.changed and result.sdk_verified,
                    'transport injection requires successful real SDK mutation')
                w.workflowEvents[#w.workflowEvents + 1] = {seq=seq(), case=workflowCase,
                    request_id=job.request_id, phase='transport', changed=result.changed,
                    sdk_verified=result.sdk_verified}
                result = {ok=false, code='readback_mismatch', may_have_written=true,
                    readback_mismatches={Full=workflowCase == 'transport-depth' and full(39)
                        or string.rep('x', 1100000)}}
            end
            return result
        end
        return executor
    end
end
local Bridge = require 'Bridge'
local started = Bridge.start()
check(started and #w.tasks == 1 and #w.http == 0 and #w.sets == 0, 'invalid Bridge.start scheduling')
local stopped = false
local ok, failure = pcall(function()
    while not stopped do
        if read(root .. '/stop') ~= nil then
            stopped = true
            Bridge.stop()
        end
        for _, co in ipairs(w.tasks) do
            if coroutine.status(co) ~= 'dead' then
                local resumed, delay = coroutine.resume(co)
                check(resumed, 'driver coroutine failed: ' .. tostring(delay))
                if coroutine.status(co) ~= 'dead' then
                    check(type(delay) == 'number' and delay >= 0 and delay <= 5, 'invalid task yield')
                    if not stopped then
                        -- Blocks this standalone subprocess only; never an LR task or Python loop.
                        -- Only explicit delayed SDK/settle yields use virtual time.
                        -- Bridge idle/backoff and Python/TCP deadlines remain real.
                        if (not maskCase and not readbackDelay) or delay > .05 then
                            assert(os.execute('/bin/sleep ' .. string.format('%.3f', delay)) == 0)
                        end
                        w.time = w.time + delay
                        if maskCase then advanceInference() end
                        for i = #w.pendingWrites, 1, -1 do
                            local pending = w.pendingWrites[i]
                            if w.time + .00001 >= pending.due then
                                local p = pending.photo
                                p.settings[pending.key] = pending.value
                                if pending.key == 'Temperature' or pending.key == 'Tint' then
                                    p.settings.WhiteBalance = 'Custom'
                                end
                                p.data.editCount, p.data.lastEditTime = p.data.editCount + 1, w.time
                                w.propagated[#w.propagated + 1] = {seq=seq(), time=w.time,
                                    photo_id=p.localIdentifier, key=pending.key, value=pending.value}
                                table.remove(w.pendingWrites, i)
                            end
                        end
                    end
                elseif not stopped then
                    check(false, 'bridge task exited before stop marker')
                end
            end
        end
    end
end)
Bridge.stop()
local selection = Json.array()
for _, p in ipairs(w.selected) do selection[#selection + 1] = describe(p) end
local evidence = {selection=selection, selections=w.selections or 0,
    initial_selection=initialSelection, module=w.module,
    selection_events=w.selectionsLog, copy_events=w.copiesLog, module_events=w.modulesLog,
    format=format, sets=w.sets, copies=w.copies, master=describe(w.master),
    initial_master=w.initialMaster, initial_current=w.initialCurrent, initial_copies=w.initialCopies,
    current=describe(w.current), work_copies=describeCopies(), restored=saved ~= nil,
    reads=w.reads, sleeps=w.sleeps, http=w.http, prepare_acks=w.prepareAcks, reloads=w.reloads,
    violations=w.violations, stopped=stopped,
    task_dead=coroutine.status(w.tasks[1]) == 'dead', failure=not ok and tostring(failure) or false}
if maskCase then
    evidence.mask = {case=maskCase, creates=w.maskCreates, attaches=w.maskAttaches,
        events=w.maskEvents, gates=w.maskGates, yields=w.maskYields, revisions=w.maskRevisions,
        pending=w.inference ~= nil, virtual_settle_time=true}
end
if workflowCase then
    evidence.workflow = {case=workflowCase, target_request_id=workflowRequestId, events=w.workflowEvents}
end
if readbackDelay then
    evidence.readback = {delay=readbackDelay, events=w.propagated,
        pending=#w.pendingWrites, virtual_settle_time=true}
end
if snapshotProbeCase then
    evidence.snapshot_probe = {case=snapshotProbeCase, calls=w.snapshotCalls}
end
write(root .. '/evidence.json', Json.encode(evidence))
if ok and stopped then
    -- A test-only substitute for LR's persistent catalog, never a product IPC channel.
    write(root .. '/catalog-state.json', Json.encode({version=1, format=format,
        master=describe(w.master), work_copies=describeCopies(), current_id=w.current.localIdentifier,
        copy_serial=w.copySerial, module=w.module, time=w.time}))
end
if not ok then io.stderr:write(tostring(failure) .. '\n'); os.exit(1) end
