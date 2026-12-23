-- Invalidate retained tasks first, even if module loading is now broken.
pcall(function()
    local state = rawget(_G, 'PALANTIR_BRIDGE_STATE')
    if type(state) ~= 'table' then return end
    if state.current then state.current.active = false end
    state.generation = state.generation + 1
end)
local ok = pcall(function()
    local bridge = require 'Bridge'
    if type(bridge) ~= 'table' or type(bridge.stop) ~= 'function' then error('shutdown_failed', 0) end
    bridge.stop()
end)
if not ok then
    pcall(function()
        local path = _PLUGIN and _PLUGIN.path
        if type(path) ~= 'string' then return end
        local file = io.open(path .. '/bridge.log', 'a')
        if not file then return end
        pcall(function()
            file:write(string.format('PALANTIR_BRIDGE %.0f shutdown - shutdown_failed\n', os.time() * 1000))
        end)
        pcall(function() file:close() end)
    end)
end
