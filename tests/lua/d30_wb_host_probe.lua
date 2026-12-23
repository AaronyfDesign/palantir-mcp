-- D30 authorized-host experiment, NOT a plugin entry point. Loading is inert.
-- Run only in an explicitly authorized disposable catalog, inside LrTasks.
-- No menu/HTTP registration, install sync, sleep-based readiness or setter retry.
local M = {}

local function environment(config)
    assert(type(config) == 'table' and config.authorized == true and config.disposable == true,
        'D30 requires current-window authorization and disposable targets')
    local keys = {authorized=true, disposable=true, catalog_id=true, photo_id=true, path=true,
        request_id=true, evidence_path=true, params=true, alive=true}
    for key in pairs(config) do assert(keys[key], 'unexpected D30 config field') end
    for _, key in ipairs({'catalog_id', 'photo_id', 'path', 'request_id', 'evidence_path'}) do
        assert(type(config[key]) == 'string' and #config[key] > 0, 'missing D30 scope')
    end
    assert(config.catalog_id:sub(1, 1) == '/' and config.path:sub(1, 1) == '/'
        and config.evidence_path:sub(1, 1) == '/', 'absolute paths required')
    assert(#config.request_id <= 80 and not config.request_id:find('[^%w_-]'), 'invalid request_id')
    assert(config.evidence_path:match('%.jsonl$') and config.evidence_path ~= config.path
        and config.evidence_path ~= config.catalog_id, 'new JSONL evidence path required')
    assert(config.alive == nil or type(config.alive) == 'function', 'alive must be a non-yielding predicate')
    local Tasks, App, Files = import 'LrTasks', import 'LrApplication', import 'LrFileUtils'
    assert(Tasks.canYield(), 'call from LrTasks.startAsyncTask')
    local Json, Bridge = require 'Json', require 'BridgeCommands'
    local Date, View, Controller = import 'LrDate', import 'LrApplicationView', import 'LrDevelopController'
    local catalog = App.activeCatalog()
    local function identity(photo)
        return {catalog_id=catalog:getPath(), photo_id=tostring(photo.localIdentifier),
            path=photo:getRawMetadata('path'), is_virtual_copy=photo:getRawMetadata('isVirtualCopy'),
            copy_name=photo:getFormattedMetadata('copyName')}
    end
    local function selected(expected)
        assert(App.activeCatalog() == catalog and catalog:getPath() == config.catalog_id, 'catalog changed')
        local photo, photos = catalog:getTargetPhoto(), catalog:getTargetPhotos()
        assert(photo and type(photos) == 'table' and photos[1] == photo and #photos == 1, 'single selection required')
        for key in pairs(photos) do assert(key == 1, 'single selection required') end
        local ref = identity(photo)
        assert(ref.photo_id == expected and ref.path == config.path, 'exact photo identity required')
        return photo
    end
    local photo = selected(config.photo_id)
    local master = photo:getRawMetadata('isVirtualCopy') and photo:getRawMetadata('masterPhoto') or photo
    assert(master and not master:getRawMetadata('isVirtualCopy') and master:getRawMetadata('path') == config.path,
        'invalid master identity')
    assert(Files.exists(config.catalog_id) == 'file' and Files.exists(config.path) == 'file', 'offline target')
    assert(not Files.exists(config.evidence_path), 'never overwrite existing evidence')
    -- Exclusive creation is checked with the SDK; the authorized evidence directory
    -- must have a single writer (this is not filesystem CAS or a durable bridge journal).
    local out = assert(io.open(config.evidence_path, 'w'))
    assert(out:close())
    local function record(stage, value)
        -- Reopen/close every record before proceeding, including the backup ACK.
        -- Do not claim fsync durability: the probe is local evidence, not /prepare.
        local line = Json.encode({stage=stage, sdk_time=Date.currentTime(), value=value}) .. '\n'
        local handle = assert(io.open(config.evidence_path, 'a'))
        local ok, err = Tasks.pcall(function() assert(handle:write(line)); assert(handle:flush()) end)
        local closed, closeError = handle:close()
        assert(ok, err); assert(closed, closeError)
    end
    local function observed(fn)
        local start = Date.currentTime()
        local ok, value = Tasks.pcall(fn)
        -- Getter errors are evidence, not ready/not-ready signals; no getter retries.
        local result = {started=start, finished=Date.currentTime(), returned=ok, type=type(value)}
        if ok then result.value = value == nil and Json.null or Json.decode(Json.encode(value))
        else result.error = tostring(value) end -- local authorized raw evidence; never bridge logs
        return result
    end
    local function sample(p)
        local ref = identity(p)
        ref.settings = Json.decode(Json.encode(p:getDevelopSettings())) -- detach before another SDK call
        ref.editCount = observed(function() return p:getRawMetadata('editCount') end)
        ref.lastEditTime = observed(function() return p:getRawMetadata('lastEditTime') end)
        return ref
    end
    local function rawCapture(stage, working, actualMaster, invocation)
        local primary = catalog:getTargetPhoto()
        local ids = Json.array()
        for _, item in pairs(catalog:getTargetPhotos()) do ids[#ids + 1] = tostring(item.localIdentifier) end
        record(stage .. ':selection', {catalog_id=catalog:getPath(),
            selected_ids=ids, primary_id=primary and tostring(primary.localIdentifier) or Json.null,
            module=View.getCurrentModuleName(), invocation=invocation,
            controller_target_identity='unavailable', observation_perturbs_scheduling=true})
        -- Two complete detached observations, no arbitrary wait or readiness loop.
        for i = 1, 2 do
            record(stage .. ':sdk:' .. i, {working=sample(working), master=sample(actualMaster)})
        end
        for _, key in ipairs({'Temperature', 'Tint', 'WhiteBalance'}) do
            record(stage .. ':controller:' .. key, observed(function() return Controller.getValue(key) end))
        end
    end
    local function capture(stage, working, actualMaster, invocation)
        local ok, err = Tasks.pcall(rawCapture, stage, working, actualMaster, invocation)
        if not ok then
            Tasks.pcall(function()
                record('collector_error', {capture_stage=stage, error_type=type(err), error=tostring(err),
                    may_have_written=true})
            end)
            error(err, 0)
        end
    end
    return {tasks=Tasks, json=Json, bridge=Bridge, date=Date, photo=photo, master=master,
        selected=selected, record=record, capture=capture}
end

function M.run(config)
    local e = environment(config)
    local ok, result = e.tasks.pcall(function()
        e.record('scope', {catalog_id=config.catalog_id, photo_id=config.photo_id, path=config.path,
            request_id=config.request_id, params=config.params, host_verified=false})
        e.capture('before', e.photo, e.master)
        e.selected(config.photo_id) -- observations may yield; never overwrite a user's changed selection
        local scope = {catalog_id=config.catalog_id, photo_id=config.photo_id,
            path=config.path, request_id=config.request_id}
        local executor = e.bridge.newWbProbe({instanceId='d30-host-probe', alive=config.alive or function() return true end,
            observe=e.capture,
            prepare=function(job, before)
                e.record('backup', {job=job, before=before})
                return {ok=true, backup_path=config.evidence_path}
            end}, scope)
        local job = {protocol=1, instance_id='d30-host-probe', server_epoch='d30-authorized-window',
            request_id=config.request_id, action='snapshot', path=config.path}
        local before = executor:execute(job)
        e.record('snapshot_result', before)
        if not before.ok then return before end
        job.action, job.params = 'apply', config.params
        job.expected_token, job.target = before.snapshot.expected_token, scope
        -- target's wire shape excludes request_id.
        job.target = {catalog_id=scope.catalog_id, photo_id=scope.photo_id, path=scope.path}
        e.record('apply_request', job)
        local applied = executor:execute(job)
        e.record('apply_result', applied) -- unmodified result, including every failure/mismatch
        -- Do not guess a new VC from its name on failure. observe records already
        -- contain its exact identity; follow-up must use that recorded photo_id.
        return applied
    end)
    if not ok then
        e.tasks.pcall(function() e.record('collector_error', {error=tostring(result), may_have_written=true}) end)
        error(result, 0)
    end
    e.record('task_returning', {host_verified=false, task_completed=false})
    return result
end

-- Invoke in a NEW SDK task after the writer returned, after switching away/back,
-- and after restart; manually select the exact recorded VC first. Never writes LR.
function M.observe(config)
    local e = environment(config)
    e.record('followup_scope', {catalog_id=config.catalog_id, photo_id=config.photo_id,
        path=config.path, request_id=config.request_id, mutation_performed=false})
    e.capture('followup', e.photo, e.master)
    e.selected(config.photo_id)
    return {mutation_performed=false, host_verified=false}
end
return M
