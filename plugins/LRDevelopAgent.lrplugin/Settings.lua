-- Local-only bridge preferences for the open-source Palantír Lightroom plugin.
-- Contains zero LLM endpoints, zero model names, and zero API keys.
local LrPrefs = import 'LrPrefs'

local M = {}

M.Defaults = {
    localPort = 8765,
    bridgePort = 8766,
    bridgeEnabled = true,
    autoReread = true,
}

function M.get()
    local p = LrPrefs.prefsForPlugin()
    return {
        localPort = p.localPort == nil and M.Defaults.localPort or p.localPort,
        bridgePort = p.bridgePort == nil and M.Defaults.bridgePort or p.bridgePort,
        bridgeEnabled = p.bridgeEnabled ~= false,
        autoReread = p.autoReread ~= false,
    }
end

return M
