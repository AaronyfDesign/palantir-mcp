-- Lightroom evaluates lifecycle files at top level; do not return a callback.
-- Bridge.start only imports/requires and schedules; all yielding work is inside it.
local ok = pcall(function()
    local bridge = require 'Bridge'
    if type(bridge) ~= 'table' or type(bridge.start) ~= 'function' then error('init_failed', 0) end
    bridge.start()
    pcall(function()
        local probe = require 'SdkCapabilityProbe'
        if type(probe) == 'table' and type(probe.runIfRequested) == 'function' then
            probe.runIfRequested()
        end
    end)
end)
if not ok then
    -- Independent fallback: even a broken require/import must not show a dialog.
    pcall(function()
        local path = _PLUGIN and _PLUGIN.path
        if type(path) ~= 'string' then return end
        local file = io.open(path .. '/bridge.log', 'a')
        if not file then return end
        pcall(function()
            file:write(string.format('PALANTIR_BRIDGE %.0f init - init_failed\n', os.time() * 1000))
        end)
        pcall(function() file:close() end)
    end)
end
