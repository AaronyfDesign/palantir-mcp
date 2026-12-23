-- Loopback-only & native desktop launcher for Palantír Studio standalone darkroom UI.
-- Supports both macOS (.app / Bundle ID) and Windows (.exe via cmd start).
-- Requiring this module performs no Lightroom SDK work.
local Json = require('Json')

local M = {}
M.DEFAULT_PORT = 8767
M.DEFAULT_BUNDLE_ID = 'com.palantir.studio.desktop'
M.DEFAULT_APP_NAME_NFC = 'Palantír Studio.app'
M.DEFAULT_APP_NAME_NFD = 'Palanti\204\129r Studio.app'
M.DEFAULT_APP_NAME = M.DEFAULT_APP_NAME_NFC
M.DEFAULT_WIN_EXES = {'Palantir-Studio.exe', 'palantir-studio-desktop.exe'}

function M.isWindows(opts)
    if opts and opts.isWindows ~= nil then
        return opts.isWindows == true
    end
    return rawget(_G, 'WIN_ENV') == true
end

function M.parsePort(raw)
    local n = tonumber(raw)
    if type(n) ~= 'number' or n ~= n or math.floor(n) ~= n or n < 1 or n > 65535 then
        return M.DEFAULT_PORT
    end
    return n
end

function M.studioUrl(port)
    return 'http://127.0.0.1:' .. tostring(M.parsePort(port)) .. '/?from=lr'
end

function M.healthUrl(port)
    return 'http://127.0.0.1:' .. tostring(M.parsePort(port)) .. '/api/health'
end

function M.shellQuote(value)
    return "'" .. tostring(value):gsub("'", "'\\''") .. "'"
end

function M.winQuote(value)
    local clean = tostring(value):gsub('["\r\n]', '')
    return '"' .. clean .. '"'
end

function M.defaultAppCandidates(opts)
    opts = opts or {}
    local prefs = opts.prefs or {}
    local list = {}
    if type(prefs.studioAppPath) == 'string' and #prefs.studioAppPath > 0 then
        list[#list + 1] = prefs.studioAppPath
    end
    if M.isWindows(opts) then
        local localApp = opts.localAppData or (os and os.getenv and os.getenv('LOCALAPPDATA'))
        local progFiles = opts.programFiles or (os and os.getenv and os.getenv('PROGRAMFILES'))
        for _, exeName in ipairs(M.DEFAULT_WIN_EXES) do
            if type(localApp) == 'string' and #localApp > 0 then
                list[#list + 1] = localApp .. '\\Palantír Studio\\' .. exeName
                list[#list + 1] = localApp .. '\\Palantir Studio\\' .. exeName
                list[#list + 1] = localApp .. '\\Programs\\Palantír Studio\\' .. exeName
            end
            if type(progFiles) == 'string' and #progFiles > 0 then
                list[#list + 1] = progFiles .. '\\Palantír Studio\\' .. exeName
                list[#list + 1] = progFiles .. '\\Palantir Studio\\' .. exeName
            end
        end
        return list
    end
    list[#list + 1] = '/Applications/' .. M.DEFAULT_APP_NAME_NFC
    list[#list + 1] = '/Applications/' .. M.DEFAULT_APP_NAME_NFD
    local home = opts.home or (os and os.getenv and os.getenv('HOME'))
    if type(home) == 'string' and #home > 0 then
        list[#list + 1] = home .. '/Applications/' .. M.DEFAULT_APP_NAME_NFC
        list[#list + 1] = home .. '/Applications/' .. M.DEFAULT_APP_NAME_NFD
    end
    return list
end

function M.findDesktopApp(opts)
    opts = opts or {}
    local exists = opts.exists
    if type(exists) ~= 'function' then
        return nil
    end
    for _, cand in ipairs(M.defaultAppCandidates(opts)) do
        if exists(cand) then
            return cand
        end
    end
    return nil
end

local function isExecOk(ok, exitCode)
    return ok and (exitCode == nil or exitCode == 0 or exitCode == true)
end

local function appendLog(msg)
    pcall(function()
        local path = _PLUGIN and _PLUGIN.path
        if type(path) ~= 'string' then return end
        local f = io.open(path .. '/bridge.log', 'a')
        if not f then return end
        f:write(string.format('PALANTIR_LAUNCHER %.0f %s\n', os.time() * 1000, tostring(msg)))
        f:close()
    end)
end

function M.checkHealth(http, port)
    local url = M.healthUrl(port)
    local ok, body, headers = pcall(http.get, url, nil, 2)
    if not ok or type(body) ~= 'string' or #body == 0 then
        return false, 'studio_unreachable'
    end
    if type(headers) == 'table' and headers.status ~= nil and headers.status ~= 200 then
        return false, 'studio_http_' .. tostring(headers.status)
    end
    local parsedOk, data = pcall(Json.decode, body)
    if not parsedOk or type(data) ~= 'table' then
        return false, 'studio_invalid_json'
    end
    if data.ok ~= true or data.studio ~= 'palantir-studio' then
        return false, 'studio_identity_mismatch'
    end
    return true, data
end

function M.launch(opts)
    opts = opts or {}
    local prefs = opts.prefs or {}
    local http = opts.http
    local dialogs = opts.dialogs
    local port = M.parsePort(opts.port or prefs.studioPort)
    local win = M.isWindows(opts)
    local lastExecErr = nil

    -- 1) Prefer launching/focusing the installed native Palantír Studio desktop shell.
    if type(opts.exec) == 'function' then
        local appPath = M.findDesktopApp(opts)
        if win then
            if appPath then
                local cmd = 'cmd /c start "" ' .. M.winQuote(appPath)
                local ok, exitCode = pcall(opts.exec, cmd)
                if isExecOk(ok, exitCode) then
                    return true, {launched = 'desktop_app_win', app_path = appPath}
                end
                lastExecErr = 'win_start_failed:' .. tostring(exitCode)
                appendLog(lastExecErr .. ' path=' .. tostring(appPath))
            end
        else
            -- 1a) Explicit/standard path via open -a (handles both NFC and NFD macOS filenames).
            if appPath then
                local cmd = 'open -a ' .. M.shellQuote(appPath)
                local ok, exitCode = pcall(opts.exec, cmd)
                if isExecOk(ok, exitCode) then
                    return true, {launched = 'desktop_app', app_path = appPath}
                end
                lastExecErr = 'open_a_failed:' .. tostring(exitCode)
                appendLog(lastExecErr .. ' path=' .. tostring(appPath))
            end

            -- 1b) Pure-ASCII macOS Bundle ID lookup (works regardless of install folder or Unicode form).
            local bundleId = (type(prefs.studioBundleId) == 'string' and #prefs.studioBundleId > 0)
                and prefs.studioBundleId or M.DEFAULT_BUNDLE_ID
            local okB, rcB = pcall(opts.exec, 'open -b ' .. M.shellQuote(bundleId))
            if isExecOk(okB, rcB) then
                return true, {launched = 'desktop_bundle_id', bundle_id = bundleId}
            end
            lastExecErr = 'open_b_failed:' .. tostring(rcB)
            appendLog(lastExecErr .. ' bundle=' .. tostring(bundleId))
        end
    end

    -- 2) Fallback: if running Studio manually in dev mode, verify loopback health and open browser.
    if http and type(http.get) == 'function' then
        local reachable, info = M.checkHealth(http, port)
        if reachable then
            http.openUrlInBrowser(M.studioUrl(port))
            return true, info
        end
        appendLog('health_fallback_failed reason=' .. tostring(info) .. ' exec=' .. tostring(lastExecErr))
        if dialogs and type(dialogs.message) == 'function' then
            local diag = lastExecErr and ('（桌面唤起诊断：' .. tostring(lastExecErr) .. '；服务检测：' .. tostring(info) .. '）\n\n') or ''
            local detail = '未能唤起 Palantír Studio.app，且未能连接到本机 Palantír 暗房服务（127.0.0.1:'
                .. tostring(port) .. '）。\n' .. diag
                .. '请确认已将 Palantír Studio.app 拖入「应用程序」文件夹（并至少手动打开过一次），或在终端启动本地服务：\n'
                .. '1) 桥接服务：uv run python -m palantir_mcp.bridge --level patch --port 8766\n'
                .. '2) 暗房界面：uv run palantir-studio --port ' .. tostring(port)
            dialogs.message('Palantír Studio 未启动', detail, 'warning')
        end
        return false, info
    end

    return false, lastExecErr or 'studio_unreachable'
end

function M.openFromLr(extra)
    local LrHttp = import('LrHttp')
    local LrDialogs = import('LrDialogs')
    local LrPrefs = import('LrPrefs')
    local LrTasks = import('LrTasks')
    local LrFileUtils = import('LrFileUtils')
    local prefs = LrPrefs.prefsForPlugin()
    return M.launch({
        http = LrHttp,
        dialogs = LrDialogs,
        prefs = prefs,
        exists = LrFileUtils.exists,
        exec = LrTasks.execute,
        photoPath = extra and extra.photoPath or nil,
    })
end

return M
