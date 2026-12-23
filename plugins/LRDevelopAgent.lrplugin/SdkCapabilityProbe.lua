-- Strictly read-only Lightroom Classic SDK capability census probe (2.5.1).
-- Never mutates settings, catalog, or selection; never invokes any setter/mutator.
local Json = require 'Json'
local M = {}

local KEYWORDS = {
    'dust', 'spot', 'heal', 'remove', 'reflect', 'distract', 'ai',
    'mask', 'auto', 'denoise', 'blur', 'lens', 'snapshot', 'rotate',
    'flip', 'orient', 'profile', 'look', 'hdr', 'tone', 'upright',
}

local CANDIDATE_CONTROLLER_METHODS = {
    'setAutoTone', 'setAutoWhiteBalance', 'resetAllDevelopAdjustments',
    'createNewMask', 'getAllMasks', 'getSelectedMask', 'deleteMask',
    'addToCurrentMask', 'subtractFromCurrentMask', 'intersectWithCurrentMask',
    'removeDust', 'autoDustRemoval', 'detectDust', 'removeReflections',
    'removeDistractions', 'removePeople', 'removeBlemishes', 'aiDenoise',
    'applyDenoise', 'enhance', 'superResolution', 'lensBlur', 'setLensBlur',
    'setUprightMode', 'applyUpright', 'getProcessVersion', 'setProcessVersion',
    'getRange', 'getValue', 'setValue', 'resetToDefault', 'resetBrushing',
    'resetCircularGradient', 'resetCrop', 'resetGradient', 'resetHealing',
    'resetMasking', 'resetRedeye', 'resetSpotRemoval', 'resetTransforms',
    'startTracking', 'stopTracking', 'getSelectedTool', 'selectTool',
    'revealPanel', 'revealAdjustedControls', 'showClipping',
}

local CANDIDATE_PHOTO_METHODS = {
    'rotateLeft', 'rotateRight', 'flipHorizontal', 'flipVertical',
    'getDevelopSettings', 'applyDevelopSettings', 'applyDevelopPreset',
    'createDevelopSnapshot', 'getDevelopSnapshots', 'applyDevelopSnapshot',
    'deleteDevelopSnapshot', 'copySettingsForSnapshot', 'snapshotName',
    'quickDevelopAdjustImage', 'quickDevelopSetTreatment', 'quickDevelopSetWhiteBalance',
    'requestJpegThumbnail', 'getRawMetadata', 'getFormattedMetadata',
    'setRawMetadata', 'getContainedCollections',
}

local function matchesKeyword(name)
    local lower = tostring(name):lower()
    for _, kw in ipairs(KEYWORDS) do
        if lower:find(kw, 1, true) then return true end
    end
    return false
end

local function enumerateMembers(obj, candidates)
    local found = {}
    local function inspectTable(tbl)
        if type(tbl) ~= 'table' then return end
        pcall(function()
            for k, v in pairs(tbl) do
                if type(k) == 'string' then
                    found[k] = type(v)
                end
            end
        end)
    end
    inspectTable(obj)
    local okMt, mt = pcall(getmetatable, obj)
    if okMt and type(mt) == 'table' and type(mt.__index) == 'table' then
        inspectTable(mt.__index)
    end
    local probed = {}
    for _, name in ipairs(candidates or {}) do
        local ok, val = pcall(function() return obj[name] end)
        local kind = ok and type(val) or 'lookup_error'
        probed[name] = kind
        if kind ~= 'nil' and found[name] == nil then
            found[name] = kind
        end
    end
    local names = Json.array()
    local keywordHits = Json.array()
    local sorted = {}
    for k in pairs(found) do sorted[#sorted + 1] = k end
    table.sort(sorted)
    for _, k in ipairs(sorted) do
        names[#names + 1] = {name = k, type = found[k]}
        if matchesKeyword(k) then
            keywordHits[#keywordHits + 1] = {name = k, type = found[k]}
        end
    end
    return {
        total_enumerated = #names,
        members = names,
        keyword_hits = keywordHits,
        candidate_probes = probed,
    }
end

function M.collect(ctrl, app, photo)
    local version = nil
    if app and type(app.versionString) == 'function' then
        local ok, v = pcall(app.versionString)
        if ok then version = tostring(v) end
    end
    local versionTable = nil
    if app and type(app.versionTable) == 'function' then
        local ok, vt = pcall(app.versionTable)
        if ok and type(vt) == 'table' then
            versionTable = {
                major = vt.major, minor = vt.minor,
                revision = vt.revision, build = vt.build,
            }
        end
    end
    local result = {
        read_only = true,
        lr_version_string = version,
        lr_version_table = versionTable,
        controller = ctrl and enumerateMembers(ctrl, CANDIDATE_CONTROLLER_METHODS) or {available = false},
        photo = photo and enumerateMembers(photo, CANDIDATE_PHOTO_METHODS) or {available = false},
    }
    return result
end

function M.runIfRequested()
    local pluginPath = _PLUGIN and _PLUGIN.path
    if type(pluginPath) ~= 'string' then return false end
    local sentinel = pluginPath .. '/.run_sdk_probe'
    local f = io.open(sentinel, 'r')
    if not f then return false end
    local outPath = f:read('*l')
    f:close()
    pcall(os.remove, sentinel)
    if type(outPath) ~= 'string' or #outPath == 0 then
        outPath = '/tmp/palantir_lr_sdk_probe.json'
    end
    local LrTasks = import 'LrTasks'
    LrTasks.startAsyncTask(function()
        pcall(function()
            local okApp, app = pcall(import, 'LrApplication')
            local okCtrl, ctrl = pcall(import, 'LrDevelopController')
            local photo = nil
            if okApp and app and type(app.activeCatalog) == 'function' then
                local okCat, cat = pcall(app.activeCatalog)
                if okCat and cat and type(cat.getTargetPhoto) == 'function' then
                    local okP, p = pcall(function() return cat:getTargetPhoto() end)
                    if okP then photo = p end
                end
            end
            local report = M.collect(okCtrl and ctrl or nil, okApp and app or nil, photo)
            local out = io.open(outPath, 'w')
            if out then
                out:write(Json.encode(report))
                out:close()
            end
        end)
    end)
    return true
end

return M
