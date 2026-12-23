local Tasks = import 'LrTasks'
local Date = import 'LrDate'
local PhotoContext = require 'PhotoContext'
local XmpEdit = require 'XmpEdit'
local Params = require 'Params'
local Xmp = require 'Xmp'
local Sidecar = require 'Sidecar'
local SidecarSync = require 'SidecarSync'
local M = {}

-- LrPhoto.applyDevelopSettings 的授权前置检查（AppAccountManager:isLicensedProduct）
-- 存在瞬时误报：NGL 授权态短暂不可用时整轮写入被拒（实测 2026-11-05 22:34 起
-- 连续三轮报错，23:48 同参数重试成功）。对这一具体错误自动重试至多 3 次，
-- 间隔 2s；其余错误保持原有立即失败语义。
local LICENSE_ERROR = 'Cannot apply develop settings unless Lightroom is licensed'
local LICENSE_RETRIES, LICENSE_RETRY_DELAY = 3, 2
-- LR 15.4.1 can expose applied settings asynchronously after the write commits.
-- Match BridgeCommands: bounded READ-ONLY polling, never a repeated SDK write.
local READBACK_BUDGET, READBACK_POLLS, READBACK_INTERVAL = 4, 81, 0.05

local function readbackMismatch(actual, settings)
    for name, target in pairs(settings) do
        local value = actual[name]
        if Params.curvesByName[name] then
            if not Params.curveEqual(value, target) then
                return 'Lightroom 未接受目标曲线 ' .. name .. '，未同步边车。'
            end
        elseif Params.modesByName[name] then
            if not Params.validateMode(name, value) or not Params.valueEqual(name, value, target) then
                return 'Lightroom 未接受目标模式 ' .. name .. '，未同步边车。'
            end
        elseif type(target) == 'number' then
            if not Params.finite(value) or math.abs(value - target) > 0.000001 then
                return 'Lightroom 未接受目标参数 ' .. name .. '，未同步边车。'
            end
        elseif value ~= target then return 'Lightroom 未接受 ' .. name .. '，未同步边车。' end
    end
    return nil
end

local function verifyReadback(photo, settings, clock, sleep)
    local started, mismatch = clock(), nil
    for poll = 1, READBACK_POLLS do
        local actual = photo:getDevelopSettings()
        mismatch = readbackMismatch(actual, settings)
        if not mismatch then return actual end
        if poll < READBACK_POLLS then
            local remaining = READBACK_BUDGET - (clock() - started)
            if remaining <= 0 then break end
            sleep(math.min(READBACK_INTERVAL, remaining))
        end
    end
    error(mismatch, 0)
end

-- Called only from a yield-capable Runtime task, after explicit approval of
-- low-confidence or curve edits. The model never controls paths, settings keys or file content.
function M.run(snapshot, plan, confirmed)
    PhotoContext.assertUnchanged(snapshot)
    if plan.confidence == 'low' and confirmed ~= true then error('低置信度方案尚未确认，未执行。', 0) end
    local edits, warnings = XmpEdit.validate(plan, snapshot.current, snapshot.settings)
    local hasCurves = XmpEdit.hasCurves(edits)
    if hasCurves and confirmed ~= true then error('曲线方案尚未确认，未执行。', 0) end
    if #edits == 0 then return {count=0, warnings=warnings, sync=SidecarSync.result('unchanged')} end
    local photo, catalog = snapshot.photo, snapshot.catalog
    if type(photo.applyDevelopSettings) ~= 'function' or type(catalog.withWriteAccessDo) ~= 'function' then
        error('当前 Lightroom 不支持所需显影写入 API，未执行。', 0)
    end
    local settings, fields = XmpEdit.toSettings(edits, snapshot.settings)
    local after = PhotoContext.afterApply(snapshot, settings)
    local path = Sidecar.path(snapshot.path, snapshot.fileFormat)
    local original = Sidecar.read(path)
    local xml = original or Xmp.newDocument(snapshot.settings.ProcessVersion)
    local existing = Xmp.fieldPresence(xml)
    if (settings.Temperature ~= nil or settings.Tint ~= nil)
        and (existing.IncrementalTemperature ~= nil or existing.IncrementalTint ~= nil) then
        error('此边车含相对白平衡字段，与开尔文目标冲突。请先由 LR 保存原片元数据后重新分析。', 0)
    end
    if (settings.IncrementalTemperature ~= nil or settings.IncrementalTint ~= nil)
        and (existing.Temperature ~= nil or existing.Tint ~= nil) then
        error('此边车含绝对白平衡字段，与相对目标冲突。请先由 LR 保存原片元数据后重新分析。', 0)
    end
    local updated = Xmp.merge(xml, fields)
    local tx = Sidecar.prepare(path, original, updated, hasCurves)
    local applied, commitWarning = false, nil
    local ok, result = Tasks.pcall(function()
        PhotoContext.assertUnchanged(snapshot)
        local written, licenseFailure = false, false
        for attempt = 1, (hasCurves and 1 or LICENSE_RETRIES) do
            local open, invoked = true, false
            local okWrite, errWrite = Tasks.pcall(function()
                PhotoContext.assertUnchanged(snapshot)
                local status = catalog:withWriteAccessDo('LR 显影助手', function()
                    if hasCurves then
                        if not open then return end
                        if invoked then error('Lightroom 重复调用写入事务，已停止。', 0) end
                        invoked = true
                    end
                    PhotoContext.assertUnchanged(snapshot)
                    if Sidecar.read(path) ~= original then error('边车已改变，未应用照片参数。', 0) end
                    if hasCurves then
                        if not open then return end
                        applied = true -- Unknown result is never replayed.
                    end
                    -- Do not let SDK mutation of array arguments rewrite our expected targets.
                    local patch = XmpEdit.toSettings(edits, snapshot.settings)
                    photo:applyDevelopSettings(patch)
                end, {timeout=5, asynchronous=false})
                if hasCurves and not applied then error('Lightroom 未执行曲线写入事务。', 0) end
                if status ~= 'executed' then error('Lightroom 目录正忙，本次未写入，请稍后重试。', 0) end
            end)
            open = false
            if okWrite then written = true; break end
            if hasCurves or not tostring(errWrite):find(LICENSE_ERROR, 1, true) then error(errWrite, 0) end
            licenseFailure = true
            if attempt < LICENSE_RETRIES then Tasks.sleep(LICENSE_RETRY_DELAY) end
        end
        if not written then
            error('Lightroom 授权检查连续 ' .. LICENSE_RETRIES .. ' 次未通过'
                .. '（applyDevelopSettings 前置授权的瞬时误报，稍后重试通常可恢复）。'
                .. '请确认已登录 Creative Cloud 且订阅有效，然后重试本方案。', 0)
        end
        applied = true
        -- Read only after the write transaction commits; reads inside it can see
        -- the old values. No unsupported controller/selectPhoto API is needed.
        -- Dependencies are namespace methods so offline tests can inject a
        -- deterministic clock/sleep without wall-clock delays or a test-only API.
        local actual = verifyReadback(photo, settings, Date.currentTime, Tasks.sleep)
        if hasCurves then PhotoContext.assertUnrequested(snapshot.settings, actual, settings) end
        commitWarning = Sidecar.commit(tx)
        if commitWarning then warnings[#warnings + 1] = commitWarning end
        return {count=#edits, path=path, backup=original and path .. '.bak' or nil,
            warnings=warnings, edits=edits}
    end)
    local cleanupOK, cleaned = Tasks.pcall(function() return Sidecar.discard(tx) end)
    cleaned = cleanupOK and cleaned == true
    if not ok then
        local prefix = applied and (hasCurves
            and '【部分完成】Lightroom 可能已修改，但边车同步未完成；请核对参数与 .bak，勿重放方案。\n'
            or '【部分完成】Lightroom 已修改，但边车同步未完成。可在 LR 撤销，并检查边车及 .bak。\n')
            or '本次未完成应用。\n'
        error(prefix .. tostring(result) .. (not cleaned and '\n临时文件清理失败，请检查照片目录。' or ''), 0)
    end
    if not cleaned then result.warnings[#result.warnings + 1] = '临时文件清理失败，请检查照片目录。' end
    result.sync = SidecarSync.result('manual_sync_required')
    if original == updated then
        result.sync = SidecarSync.result('unchanged')
    elseif cleaned and not commitWarning then
        -- This hook is OUTSIDE the write/retry transaction. Even a broken hook
        -- cannot turn a committed sidecar into an apply failure or replay edits.
        local synced, sync = Tasks.pcall(function()
            local value = SidecarSync.run(after, updated)
            return SidecarSync.result(type(value) == 'table' and rawget(value, 'status') or nil, value)
        end)
        if synced then result.sync = sync end
    end
    return result
end
return M
