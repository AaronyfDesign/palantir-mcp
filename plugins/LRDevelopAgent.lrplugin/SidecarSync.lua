-- Post-commit hook only: no writes, shell, selection changes, activation or retry.
local Tasks = import 'LrTasks'
local Json = require 'Json'
local Context = require 'PhotoContext'
local Params = require 'Params'
local M = {}
local MANUAL = '侧载已写入；请手动执行「元数据→从文件读取元数据」，并核对 LR。勿重新应用方案。'
local VERIFIED = '侧载已写入；目录与文件的已核验参数一致，LR 界面尚未核验，请核对 LR。勿重新应用方案。'
local UNCHANGED = '侧载无字节变化，未触发自动同步。'
local TOO_LARGE = '完整预期参数的 HTTP 请求体超过 64 KiB，未发送自动同步通知；参数未截断。' .. MANUAL
local UNKNOWN = '自动读回可能已发送，结果尚未确认；请先核对 LR 与侧载，勿重复触发或重新应用方案。'
    .. '核对后再决定是否手动同步。'
local PROTECTED = '自动读回已暂停以保护现有编辑；请先核对目录与侧载差异，再决定是否手动同步。勿重新应用方案。'
local protectedReasons = {protected_photo=true, unverifiable_reload_scope=true,
    catalog_sidecar_conflict_outside_write=true, expected_context_changed=true}
local MAX_BODY_BYTES, MAX_RESPONSE_BYTES = 64 * 1024, 64 * 1024

-- Construct fresh, fixed-schema results. Never forward response text or exceptions.
function M.result(status, evidence)
    local function flag(key) return type(evidence) == 'table' and rawget(evidence, key) == true end
    local catalog, sidecar, dispatched = flag('catalog_verified'), flag('sidecar_verified'), flag('dispatched')
    if status == 'parameters_verified' then
        if not (catalog and sidecar and dispatched) then status = 'manual_sync_required' end
    elseif status ~= 'disabled' and status ~= 'unchanged' then
        status = 'manual_sync_required'
    end
    if status == 'disabled' or status == 'unchanged' then catalog, sidecar, dispatched = false, false, false end
    -- Preserve ONLY fixed local diagnostics through Apply/App sanitization. HTTP
    -- response messages never enter here. false means unconfirmed, NOT unexecuted.
    local message = MANUAL
    if status == 'parameters_verified' then message = VERIFIED
    elseif status == 'unchanged' then message = UNCHANGED
    elseif status == 'manual_sync_required' and type(evidence) == 'table' then
        local diagnostic = rawget(evidence, 'message')
        if diagnostic == TOO_LARGE then message = TOO_LARGE
        elseif diagnostic == UNKNOWN then message = UNKNOWN
        elseif diagnostic == PROTECTED then message = PROTECTED end
    end
    return {status=status, completed=false, catalog_verified=catalog, sidecar_verified=sidecar,
        dispatched=dispatched, message=message}
end

local function unknownResult()
    return M.result('manual_sync_required', {message=UNKNOWN})
end

-- Only a valid HTTP response may provide evidence or a known reason. Do not
-- forward value.message, even if it impersonates one of our fixed diagnostics.
local function responseResult(value)
    if type(value) ~= 'table' or value == Json.null or Json.isArray(value)
        or (value.error ~= nil and value.error ~= Json.null) or value.code ~= nil
        or (value.status ~= 'parameters_verified' and value.status ~= 'manual_sync_required'
            and value.status ~= 'disabled') then return unknownResult() end
    for _, key in ipairs({'catalog_verified', 'sidecar_verified', 'dispatched', 'completed'}) do
        if value[key] ~= nil and type(value[key]) ~= 'boolean' then return unknownResult() end
    end
    for _, key in ipairs({'reason', 'dispatch_outcome'}) do
        if value[key] ~= nil and type(value[key]) ~= 'string' then return unknownResult() end
    end
    local evidence = {catalog_verified=value.catalog_verified == true,
        sidecar_verified=value.sidecar_verified == true, dispatched=value.dispatched == true}
    -- An uncertain dispatch takes precedence over apparent success/disabled or a
    -- protection reason: none can establish that repeating the menu is safe.
    if value.dispatch_outcome == 'unknown' or value.dispatch_outcome == 'unknown_outcome' then
        evidence.message = UNKNOWN
        return M.result('manual_sync_required', evidence)
    end
    if protectedReasons[value.reason] then
        evidence.message = PROTECTED
        return M.result('manual_sync_required', evidence)
    end
    if value.status == 'parameters_verified'
        and not (evidence.catalog_verified and evidence.sidecar_verified and evidence.dispatched) then
        return unknownResult()
    end
    if value.status == 'disabled'
        and (evidence.catalog_verified or evidence.sidecar_verified or evidence.dispatched) then
        return unknownResult()
    end
    return M.result(value.status, evidence)
end

-- snapshot.settings must be the full expected POST-apply settings, not the old
-- analysis values or a new unchecked read. Python additionally checks ALL selected photos.
local function preflight(snapshot)
    local _, photo = Context.assertUnchanged(snapshot)
    if photo:getRawMetadata('path') ~= snapshot.path or photo:getRawMetadata('isVirtualCopy') ~= false
        or photo:getRawMetadata('fileFormat') ~= 'RAW' then return false end
    -- Reads may yield. Keep the SAME cancellation-bound snapshot; assertUnchanged
    -- reads the latest selected wrapper without replacing the expected settings.
    Context.assertUnchanged(snapshot)
    return true
end

-- Called once by Apply, only after a byte-changing commit AND transaction cleanup.
-- The server owns --reread-delay. A timeout is an unknown outcome, never a retry.
function M.run(snapshot, updated)
    local postAttempted = false
    local ok, result = Tasks.pcall(function()
        local config = require('Settings').get()
        if config.autoReread == false then return M.result('disabled') end
        local port = config.localPort
        if port == nil then port = 8765 end
        if type(port) ~= 'number' or port ~= port or port < 1 or port > 65535 or port ~= math.floor(port)
            or WIN_ENV or MAC_ENV ~= true then return M.result('manual_sync_required') end
        if type(snapshot) ~= 'table' or type(snapshot.path) ~= 'string'
            or snapshot.path:sub(1, 1) ~= '/' or snapshot.path:find('%c')
            or type(updated) ~= 'string' or updated == '' then return M.result('manual_sync_required') end
        local extension = snapshot.path:match('%.([^./]+)$')
        if not extension or (extension:lower() ~= 'nef' and extension:lower() ~= 'cr3') then
            return M.result('manual_sync_required')
        end
        -- Detach SDK tables as in BridgeCommands.copy before JSON: nested
        -- sequences survive, and explicit JSON arrays/null keep their types.
        local expected = Context.afterApply(snapshot, {})
        local catalog, photo = expected.catalog, expected.photo
        if (type(catalog) ~= 'table' and type(catalog) ~= 'userdata')
            or (type(photo) ~= 'table' and type(photo) ~= 'userdata') then
            return M.result('manual_sync_required')
        end
        if expected.catalogPath == nil and type(catalog.getPath) == 'function' then
            expected.catalogPath = catalog:getPath()
        end
        local id = photo.localIdentifier
        if type(expected.catalogPath) ~= 'string' or not expected.catalogPath:find('%S')
            or (type(id) ~= 'string' and not Params.finite(id)) or not tostring(id):find('%S') then
            return M.result('manual_sync_required') -- No UUID/path-based identity guessing.
        end
        for key in pairs(expected.settings) do
            if type(key) ~= 'string' then return M.result('manual_sync_required') end
        end
        local md5 = (import 'LrMD5').computeMd5(updated)
        if type(md5) ~= 'string' or #md5 ~= 32 or not md5:match('^[%x]+$') then
            return M.result('manual_sync_required')
        end
        local body = Json.encode({path=expected.path, sidecar_md5=md5:lower(),
            expected_context={catalog_id=expected.catalogPath, photo_id=tostring(id), settings=expected.settings}})
        if #body > MAX_BODY_BYTES then
            return M.result('manual_sync_required', {message=TOO_LARGE})
        end
        local Http = import 'LrHttp'
        local url = 'http://127.0.0.1:' .. string.format('%d', port) .. '/sidecar/sync'
        local requestHeaders = {{field='Content-Type', value='application/json'},
            {field='X-Palantir-Client', value='lightroom'}}
        -- Last check AFTER hashing/encoding/import, immediately before the only
        -- post. Cancellation is inherited and checked after all yielding SDK reads.
        if not preflight(expected) then return M.result('manual_sync_required') end
        postAttempted = true -- The call can throw/yield after the server already acted.
        local response, headers = Http.post(url, body, requestHeaders, 'POST', 65)
        if type(headers) ~= 'table' or (headers.status ~= 200 and headers.status ~= '200')
            or (headers.error ~= nil and headers.error ~= Json.null)
            or type(response) ~= 'string' or #response > MAX_RESPONSE_BYTES then
            return unknownResult()
        end
        return responseResult(Json.decode(response))
    end)
    if not ok then
        return postAttempted and unknownResult() or M.result('manual_sync_required')
    end
    return result
end
return M
