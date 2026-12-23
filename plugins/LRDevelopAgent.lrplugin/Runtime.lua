local LrFunctionContext = import 'LrFunctionContext'
local LrTasks = import 'LrTasks'
local LrDialogs = import 'LrDialogs'
local M = {}

function M.message(err)
    -- Local errors can contain file paths, but never display a stored secret.
    local text = tostring(err or '未知错误')
    local ok, prefs = pcall(function() return (import 'LrPrefs').prefsForPlugin() end)
    if ok and prefs and type(prefs.apiKey) == 'string' and #prefs.apiKey > 0 then
        local key = prefs.apiKey:gsub('(%W)', '%%%1')
        text = text:gsub(key, '[已隐藏 API Key]')
    end
    text = text:gsub('[Bb]earer%s+[%w%._%-]+', 'Bearer [已隐藏]')
    if #text > 2000 then
        local cut = 2001
        while cut > 1 and text:byte(cut) >= 128 and text:byte(cut) < 192 do cut = cut - 1 end
        text = text:sub(1, cut - 1) .. '…'
    end
    return text
end
local function report(err, onError)
    local message = M.message(err)
    if onError then
        local ok = pcall(onError, message) -- Error callbacks only update UI, never yield.
        if ok then return end
    end
    pcall(function() LrDialogs.message('LR 显影助手', message, 'critical') end)
end
function M.call(name, fn, onError)
    -- Button actions can call yielding SDK functions (e.g. the modal settings
    -- dialog); a native pcall cannot be resumed across a yield and would kill
    -- the dialog task. LrTasks.pcall is safe in and out of async tasks.
    local ok, result = LrTasks.pcall(function()
        return LrFunctionContext.callWithContext(name, fn)
    end)
    if not ok then report(result, onError) end
    return ok, result
end
function M.async(name, fn, onError)
    local started, err = pcall(function()
        LrTasks.startAsyncTask(function()
            local ok, result = LrTasks.pcall(function()
                return LrFunctionContext.callWithContext(name, fn)
            end)
            if not ok then report(result, onError) end
        end)
    end)
    if not started then report(err, onError) end
end
return M
