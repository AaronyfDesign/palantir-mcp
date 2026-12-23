package.path = 'plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path
local Launcher = require('StudioLauncher')
local ExportProvider = require('StudioExportProvider')

local passed = 0
local function test(name, fn)
    fn()
    passed = passed + 1
end

test('parsePort accepts valid integers and falls back to 8767', function()
    assert(Launcher.parsePort(nil) == 8767)
    assert(Launcher.parsePort('') == 8767)
    assert(Launcher.parsePort(0) == 8767)
    assert(Launcher.parsePort(65536) == 8767)
    assert(Launcher.parsePort(8767.5) == 8767)
    assert(Launcher.parsePort('18767') == 18767)
    assert(Launcher.parsePort(8767) == 8767)
end)

test('urls stay strictly on 127.0.0.1 loopback', function()
    assert(Launcher.studioUrl(8767) == 'http://127.0.0.1:8767/?from=lr')
    assert(Launcher.healthUrl(18767) == 'http://127.0.0.1:18767/api/health')
end)

test('launch prefers installed macOS desktop app bundle over browser', function()
    local executedCmd, browserCalled = nil, false
    local ok, info = Launcher.launch({
        exists = function(p) return p == '/Applications/Palantír Studio.app' end,
        exec = function(cmd) executedCmd = cmd; return 0 end,
        http = {
            get = function() browserCalled = true; return nil, nil end,
            openUrlInBrowser = function() browserCalled = true end,
        },
    })
    assert(ok == true and info.launched == 'desktop_app')
    assert(executedCmd == "open -a '/Applications/Palantír Studio.app'")
    assert(browserCalled == false)
end)

test('launch falls back to pure-ASCII macOS Bundle ID when app is installed outside /Applications', function()
    local executedCmds = {}
    local ok, info = Launcher.launch({
        exists = function() return false end,
        exec = function(cmd)
            executedCmds[#executedCmds + 1] = cmd
            return 0
        end,
    })
    assert(ok == true and info.launched == 'desktop_bundle_id')
    assert(#executedCmds == 1 and executedCmds[1] == "open -b 'com.palantir.studio.desktop'")
end)

test('shellQuote safely escapes single quotes in custom app path', function()
    assert(Launcher.shellQuote("/opt/o'neil/Palantír Studio.app") == "'/opt/o'\\''neil/Palantír Studio.app'")
end)

test('launch opens browser when desktop app is absent and Palantír Studio health passes', function()
    local openedUrl, warned = nil, false
    local http = {
        get = function(url)
            assert(url == 'http://127.0.0.1:18767/api/health')
            return '{"ok":true,"studio":"palantir-studio","bridge_connected":true}', {status=200}
        end,
        openUrlInBrowser = function(url) openedUrl = url end,
    }
    local dialogs = {message = function() warned = true end}
    local ok, info = Launcher.launch({http=http, dialogs=dialogs, prefs={studioPort=18767}})
    assert(ok == true and info.bridge_connected == true)
    assert(openedUrl == 'http://127.0.0.1:18767/?from=lr')
    assert(warned == false)
end)

test('launch refuses non-Palantír service and does not open browser', function()
    local opened, warnTitle = false, nil
    local http = {
        get = function() return '{"ok":true,"studio":"something-else"}', {status=200} end,
        openUrlInBrowser = function() opened = true end,
    }
    local dialogs = {message = function(title) warnTitle = title end}
    local ok, reason = Launcher.launch({http=http, dialogs=dialogs})
    assert(ok == false and reason == 'studio_identity_mismatch')
    assert(opened == false and warnTitle ~= nil)
end)

test('launch shows startup instructions when Studio is offline', function()
    local opened, warnBody = false, nil
    local http = {
        get = function() return nil, nil end,
        openUrlInBrowser = function() opened = true end,
    }
    local dialogs = {message = function(_, body) warnBody = body end}
    local ok, reason = Launcher.launch({http=http, dialogs=dialogs})
    assert(ok == false and reason == 'studio_unreachable')
    assert(opened == false and warnBody:find('palantir-studio', 1, true) ~= nil)
end)

test('StudioExportProvider skips all pixel rendering via exportSession before render starts', function()
    local skippedCount = 0
    local launchedWith = nil
    local renditions = {
        {
            photo = {getRawMetadata = function(_, key) assert(key == 'path'); return '/photos/DSC_0001.NEF' end},
            skipRender = function() skippedCount = skippedCount + 1 end,
        },
        {
            photo = {getRawMetadata = function() return '/photos/DSC_0002.NEF' end},
            skipRender = function() skippedCount = skippedCount + 1 end,
        },
    }
    local fakeCtx = {
        exportSession = {
            renditions = function()
                local i = 0
                return function()
                    i = i + 1
                    return renditions[i]
                end
            end,
        },
        renditions = function()
            error('must not start rendering via exportContext:renditions()')
        end,
    }
    local count, firstPath = ExportProvider.runExport(fakeCtx, function(arg) launchedWith = arg end)
    assert(count == 2 and skippedCount == 2)
    assert(firstPath == '/photos/DSC_0001.NEF')
    assert(launchedWith ~= nil and launchedWith.photoPath == '/photos/DSC_0001.NEF')
end)

print('StudioLauncher: ' .. tostring(passed) .. ' tests passed')
