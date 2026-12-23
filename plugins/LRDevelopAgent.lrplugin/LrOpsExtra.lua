-- Extended Lightroom Classic SDK operations (delegated from LrOps.lua):
--   mask_edit        : edit ANY existing mask (including user-painted Brush Mask/Paint,
--                      AI Mask/Image, Linear/Radial Gradient, RangeMask): 16 Local* params,
--                      name, active toggle, and invert — preserving strokes & unknown fields
--   mask_delete      : delete a mask by correction_id on working virtual copy
--   mask_geom_create : create linear_gradient / radial_gradient / luminance_range / color_range
--                      mask or attach as boolean sub-mask (add/subtract/intersect)
--   vc_list          : read-only list of master + virtual copies for active photo
--   vc_rename        : rename current working virtual copy (refuses protected names)
--   sync_settings    : batch-sync selected develop modules onto new working VCs of target_paths
local Json = require 'Json'
local Params = require 'Params'

local M = {}

local GROUPS = 'MaskGroupBasedCorrections'
local LOCAL_KEYS = {
    LocalExposure2012 = true, LocalContrast2012 = true, LocalHighlights2012 = true,
    LocalShadows2012 = true, LocalWhites2012 = true, LocalBlacks2012 = true,
    LocalClarity2012 = true, LocalDehaze = true, LocalTexture = true,
    LocalSaturation = true, LocalTemperature = true, LocalTint = true,
    LocalSharpness = true, LocalLuminanceNoise = true, LocalMoire = true,
    LocalDefringe = true,
}
local GEOM_TYPES = {
    linear_gradient = true,
    radial_gradient = true,
    luminance_range = true,
    color_range = true,
}
local SUB_OPS = {add = 0, subtract = 1, intersect = 2}

local SYNC_MODULES = {
    basic = true, tone_curve = true, hsl = true, color_grade = true,
    detail = true, effects = true, lens = true, calibration = true,
    transform = true, crop = true, profile = true, hdr = true, masks = true, all = true,
}

local MODULE_PREFIXES = {
    basic = {
        'WhiteBalance', 'Temperature', 'Tint', 'IncrementalTemperature', 'IncrementalTint',
        'Exposure2012', 'Contrast2012', 'Highlights2012', 'Shadows2012', 'Whites2012',
        'Blacks2012', 'Texture', 'Clarity2012', 'Dehaze', 'Vibrance', 'Saturation',
        'ConvertToGrayscale', 'GrayMixer',
    },
    tone_curve = {
        'ToneCurvePV2012', 'ToneCurveName2012', 'EnableToneCurve', 'Parametric', 'CurveRefine',
    },
    hsl = {'HueAdjustment', 'SaturationAdjustment', 'LuminanceAdjustment', 'EnableColorAdjustments'},
    color_grade = {'ColorGrade', 'SplitToning', 'EnableSplitToning'},
    detail = {'Sharpness', 'Sharpen', 'LuminanceSmoothing', 'LuminanceNoiseReduction', 'ColorNoiseReduction', 'EnableDetail'},
    effects = {'PostCropVignette', 'Grain', 'EnableEffects'},
    lens = {'LensProfile', 'LensManualDistortion', 'Vignette', 'Defringe', 'AutoLateralCA', 'EnableLensCorrections'},
    calibration = {'ShadowTint', 'RedHue', 'RedSaturation', 'GreenHue', 'GreenSaturation', 'BlueHue', 'BlueSaturation', 'EnableCalibration'},
    transform = {'Perspective', 'Upright', 'EnableTransform'},
    crop = {'HasCrop', 'CropTop', 'CropLeft', 'CropBottom', 'CropRight', 'CropAngle', 'CropConstrainToWarp'},
    profile = {'CameraProfile', 'Look'},
    hdr = {'HDREditMode', 'HDRMaxValue', 'SDRBlend', 'SDRBrightness', 'SDRContrast', 'SDRHighlights', 'SDRShadows', 'SDRWhites', 'SDRClarity'},
    masks = {'MaskGroupBasedCorrections', 'EnableMaskGroupBasedCorrections'},
}

local function object(v)
    return type(v) == 'table' and v ~= Json.null and not Json.isArray(v)
end

local function text(v, maxLen)
    return type(v) == 'string' and #v > 0 and #v <= (maxLen or 256)
        and v:find('%S') ~= nil and not v:find('[%z\1-\31\127]')
end

local function onlyKeys(t, allowed)
    for k in pairs(t) do if not allowed[k] then return false end end
    return true
end

local function finite(v)
    return Params.finite(v)
end

-- Plain Lua table deep-copy WITHOUT Json.array metatable: Lightroom Classic's
-- photo:applyDevelopSettings() rejects tables carrying custom metatables.
local function plainClone(v, seen)
    if type(v) ~= 'table' or v == Json.null then return v end
    seen = seen or {}
    if seen[v] then return seen[v] end
    local out = {}
    seen[v] = out
    for k, item in pairs(v) do out[k] = plainClone(item, seen) end
    return out
end

local function validateLocalParams(params)
    if not object(params) or next(params) == nil then return false end
    for k, v in pairs(params) do
        if not LOCAL_KEYS[k] or not finite(v) then return false end
        if k == 'LocalExposure2012' then
            if v < -4 or v > 4 then return false end
        else
            if v < -1 or v > 1 then return false end
        end
    end
    return true
end

local function makeId(prefix, reqId, salt)
    local h = 5381
    local src = tostring(prefix) .. ':' .. tostring(reqId) .. ':' .. tostring(salt)
    for i = 1, #src do h = ((h * 33) + src:byte(i)) % 4294967296 end
    return string.format('%08X%08X%08X%08X', h, (h * 2654435761) % 4294967296,
        (#src * 97 + h) % 4294967296, (h + 0x9E3779B9) % 4294967296)
end

local function makeUuid(prefix, reqId, salt)
    local hex = makeId(prefix, reqId, salt)
    return string.format('%s-%s-4%s-8%s-%s',
        hex:sub(1, 8), hex:sub(9, 12), hex:sub(14, 16), hex:sub(18, 20), hex:sub(21, 32))
end

local function findMaskIndex(groups, cid)
    if type(groups) ~= 'table' then return nil end
    for i, g in ipairs(groups) do
        if object(g) and g.CorrectionSyncID == cid then return i end
    end
    return nil
end

local function approxEq(a, b, eps)
    return finite(a) and finite(b) and math.abs(a - b) <= (eps or 1e-4)
end

function M.validateOps(action, ops)
    if action == 'vc_list' then
        return ops == nil or (object(ops) and next(ops) == nil)
    end
    if not object(ops) then return false end

    if action == 'mask_edit' then
        if not onlyKeys(ops, {correction_id=true, name=true, active=true, invert=true, params=true}) then
            return false
        end
        if not text(ops.correction_id, 4096) then return false end
        local hasChange = false
        if ops.name ~= nil then
            if not text(ops.name, 128) then return false end
            hasChange = true
        end
        if ops.active ~= nil then
            if type(ops.active) ~= 'boolean' then return false end
            hasChange = true
        end
        if ops.invert ~= nil then
            if type(ops.invert) ~= 'boolean' then return false end
            hasChange = true
        end
        if ops.params ~= nil then
            if not validateLocalParams(ops.params) then return false end
            hasChange = true
        end
        return hasChange
    end

    if action == 'mask_delete' then
        return onlyKeys(ops, {correction_id=true}) and text(ops.correction_id, 4096)
    end

    if action == 'mask_geom_create' then
        local allowed = {
            mask_type=true, name=true, invert=true, sub_op=true,
            target_correction_id=true, geometry=true, params=true,
        }
        if not onlyKeys(ops, allowed) then return false end
        if type(ops.mask_type) ~= 'string' or not GEOM_TYPES[ops.mask_type] then return false end
        if ops.name ~= nil and not text(ops.name, 128) then return false end
        if ops.invert ~= nil and type(ops.invert) ~= 'boolean' then return false end
        if ops.sub_op ~= nil then
            if type(ops.sub_op) ~= 'string' or SUB_OPS[ops.sub_op] == nil then return false end
        end
        if ops.target_correction_id ~= nil then
            if not text(ops.target_correction_id, 4096) then return false end
        elseif ops.params == nil then
            return false
        end
        if ops.params ~= nil and not validateLocalParams(ops.params) then return false end
        if not object(ops.geometry) then return false end
        local g = ops.geometry
        if ops.mask_type == 'linear_gradient' then
            if not onlyKeys(g, {ZeroX=true, ZeroY=true, FullX=true, FullY=true}) then return false end
            for _, k in ipairs({'ZeroX', 'ZeroY', 'FullX', 'FullY'}) do
                if not finite(g[k]) or g[k] < -0.5 or g[k] > 1.5 then return false end
            end
            return true
        elseif ops.mask_type == 'radial_gradient' then
            if not onlyKeys(g, {Top=true, Left=true, Bottom=true, Right=true, Angle=true, Feather=true, Midpoint=true, Roundness=true}) then
                return false
            end
            for _, k in ipairs({'Top', 'Left', 'Bottom', 'Right'}) do
                if not finite(g[k]) or g[k] < -0.5 or g[k] > 1.5 then return false end
            end
            if g.Top >= g.Bottom or g.Left >= g.Right then return false end
            if g.Angle ~= nil and (not finite(g.Angle) or g.Angle < -180 or g.Angle > 180) then return false end
            if g.Feather ~= nil and (not finite(g.Feather) or g.Feather < 0 or g.Feather > 100) then return false end
            if g.Midpoint ~= nil and (not finite(g.Midpoint) or g.Midpoint < 0 or g.Midpoint > 100) then return false end
            if g.Roundness ~= nil and (not finite(g.Roundness) or g.Roundness < -100 or g.Roundness > 100) then return false end
            return true
        elseif ops.mask_type == 'luminance_range' then
            if not onlyKeys(g, {low=true, high=true, low_feather=true, high_feather=true}) then return false end
            if not finite(g.low) or not finite(g.high) or g.low < 0 or g.high > 1 or g.low >= g.high then return false end
            local lf = g.low_feather ~= nil and g.low_feather or g.low
            local hf = g.high_feather ~= nil and g.high_feather or g.high
            if not finite(lf) or not finite(hf) or lf < 0 or lf > g.low or hf < g.high or hf > 1 then return false end
            return true
        elseif ops.mask_type == 'color_range' then
            if not onlyKeys(g, {L=true, a=true, b=true, refine=true}) then return false end
            if not finite(g.L) or g.L < 0 or g.L > 1 then return false end
            if not finite(g.a) or g.a < -1 or g.a > 1 then return false end
            if not finite(g.b) or g.b < -1 or g.b > 1 then return false end
            if g.refine ~= nil and (not finite(g.refine) or g.refine < 0 or g.refine > 100) then return false end
            return true
        end
        return false
    end

    if action == 'vc_rename' then
        return onlyKeys(ops, {copy_name=true}) and text(ops.copy_name, 128)
    end

    if action == 'sync_settings' then
        if not onlyKeys(ops, {target_paths=true, modules=true, copy_prefix=true}) then return false end
        if type(ops.target_paths) ~= 'table' or #ops.target_paths < 1 or #ops.target_paths > 50 then
            return false
        end
        for _, p in ipairs(ops.target_paths) do
            if not text(p, 4096) then return false end
        end
        if type(ops.modules) ~= 'table' or #ops.modules < 1 or #ops.modules > 14 then return false end
        for _, mod in ipairs(ops.modules) do
            if type(mod) ~= 'string' or not SYNC_MODULES[mod] then return false end
        end
        if ops.copy_prefix ~= nil and not text(ops.copy_prefix, 64) then return false end
        return true
    end

    return false
end

local function buildGeomComponent(ops, reqId, salt)
    local maskUuid = makeUuid('maskid', reqId, salt)
    local syncId = makeId('mask', reqId, salt)
    local inverted = ops.invert == true
    local blend = SUB_OPS[ops.sub_op or 'add'] or 0
    local g = ops.geometry
    if ops.mask_type == 'linear_gradient' then
        return {
            What = 'Mask/Gradient', MaskActive = true, MaskBlendMode = blend,
            MaskID = maskUuid, MaskInverted = inverted, MaskSyncID = syncId, MaskValue = 1,
            ZeroX = g.ZeroX, ZeroY = g.ZeroY, FullX = g.FullX, FullY = g.FullY,
        }
    elseif ops.mask_type == 'radial_gradient' then
        return {
            What = 'Mask/CircularGradient', MaskActive = true, MaskBlendMode = blend,
            MaskID = maskUuid, MaskInverted = inverted, MaskSyncID = syncId, MaskValue = 1,
            Top = g.Top, Left = g.Left, Bottom = g.Bottom, Right = g.Right,
            Angle = g.Angle or 0, Feather = g.Feather or 50,
            Midpoint = g.Midpoint or 50, Roundness = g.Roundness or 0,
            Flipped = not inverted,
        }
    elseif ops.mask_type == 'luminance_range' then
        local lf = g.low_feather ~= nil and g.low_feather or g.low
        local hf = g.high_feather ~= nil and g.high_feather or g.high
        return {
            What = 'Mask/RangeMask', MaskActive = true, MaskBlendMode = blend,
            MaskID = maskUuid, MaskInverted = inverted, MaskSyncID = syncId, MaskValue = 1,
            Type = 'Luminance',
            LumRange = {lf, g.low, g.high, hf},
            LuminanceDepthSampleInfo = '0 0 0 0',
        }
    else
        return {
            What = 'Mask/RangeMask', MaskActive = true, MaskBlendMode = blend,
            MaskID = maskUuid, MaskInverted = inverted, MaskSyncID = syncId, MaskValue = 1,
            Type = 'Color',
            ColorAmount = g.refine or 50,
            PointModels = {{g.L, g.a, g.b}},
        }
    end
end

local function filterSettingsForModules(settings, modules)
    local wantAll = false
    local prefixes = {}
    for _, mod in ipairs(modules) do
        if mod == 'all' then wantAll = true; break end
        for _, pref in ipairs(MODULE_PREFIXES[mod] or {}) do
            prefixes[#prefixes + 1] = pref
        end
    end
    local patch = {}
    for k, v in pairs(settings) do
        if k ~= 'HasSettings' and k ~= 'UUID' and k ~= 'ProcessVersion' then
            local keep = wantAll
            if not keep then
                for _, pref in ipairs(prefixes) do
                    if k == pref or k:sub(1, #pref) == pref then keep = true; break end
                end
            end
            if keep then patch[k] = plainClone(v) end
        end
    end
    return patch
end

function M.execute(run, job, baseline, h, shared)
    local action = job.action
    local ops = job.ops or {}
    local fail = h.fail

    if action == 'vc_list' then
        local snap, ref = run:stable(true)
        if snap.path ~= job.path then fail('target_mismatch') end
        local master = run:invoke(ref.photo, 'getRawMetadata', 'masterPhoto') or ref.photo
        local vcs = run:invoke(master, 'getRawMetadata', 'virtualCopies') or {}
        local items = Json.array()
        local function describe(p, isVc)
            local pid = tostring(run:invoke(p, 'getRawMetadata', 'uuid') or p.localIdentifier or '')
            local cname = ''
            if isVc then
                local okc, val = run.tasks.pcall(function() return p:getFormattedMetadata('copyName') end)
                if okc and type(val) == 'string' then cname = val end
            end
            return {
                photo_id = pid,
                copy_name = cname,
                is_virtual_copy = isVc,
                is_active = (p == ref.photo),
            }
        end
        items[#items + 1] = describe(master, false)
        if type(vcs) == 'table' then
            for _, vp in ipairs(vcs) do
                items[#items + 1] = describe(vp, true)
            end
        end
        return {ok = true, code = 'ok', copies = items, count = #items}
    end

    -- All remaining actions are writes on working virtual copy
    local before, ref, master, masterBefore = shared.ensureWorkingPhoto(run, job, baseline, h)

    if action == 'mask_edit' then
        local groups = plainClone(before.settings[GROUPS] or {})
        local idx = findMaskIndex(groups, ops.correction_id)
        if not idx then fail('mask_not_found') end
        local target = groups[idx]
        if ops.name ~= nil then target.CorrectionName = ops.name end
        if ops.active ~= nil then target.CorrectionActive = ops.active end
        if ops.invert ~= nil and type(target.CorrectionMasks) == 'table' then
            for _, comp in ipairs(target.CorrectionMasks) do
                if object(comp) then
                    comp.MaskInverted = ops.invert
                    if comp.What == 'Mask/CircularGradient' then
                        comp.Flipped = not ops.invert
                    end
                end
            end
        end
        if ops.params ~= nil then
            for k, v in pairs(ops.params) do target[k] = v end
        end
        run.mayHaveWritten = true
        local status = run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Mask Edit', function()
            run:invoke(ref.photo, 'applyDevelopSettings', {[GROUPS] = groups})
        end, {timeout = 5, asynchronous = false})
        if status ~= 'executed' then fail('write_gate_busy') end
        local after = run:readPhoto(ref)
        shared.verifyMasterUnchanged(run, master, masterBefore, h)
        local afterIdx = findMaskIndex(after.settings[GROUPS], ops.correction_id)
        if not afterIdx then fail('readback_mismatch') end
        local actual = after.settings[GROUPS][afterIdx]
        if ops.name ~= nil and actual.CorrectionName ~= ops.name then fail('readback_mismatch') end
        if ops.active ~= nil and actual.CorrectionActive ~= ops.active then fail('readback_mismatch') end
        if ops.params ~= nil then
            for k, v in pairs(ops.params) do
                if not approxEq(actual[k], v, 1e-4) then fail('readback_mismatch') end
            end
        end
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            mask = {
                correction_id = ops.correction_id,
                name = actual.CorrectionName or '',
                active = actual.CorrectionActive ~= false,
                inverted = ops.invert,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if action == 'mask_delete' then
        local groups = plainClone(before.settings[GROUPS] or {})
        local idx = findMaskIndex(groups, ops.correction_id)
        if not idx then fail('mask_not_found') end
        local nextGroups = {}
        for i, g in ipairs(groups) do
            if i ~= idx then nextGroups[#nextGroups + 1] = g end
        end
        run.mayHaveWritten = true
        local status = run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Mask Delete', function()
            run:invoke(ref.photo, 'applyDevelopSettings', {[GROUPS] = nextGroups})
        end, {timeout = 5, asynchronous = false})
        if status ~= 'executed' then fail('write_gate_busy') end
        local after = run:readPhoto(ref)
        shared.verifyMasterUnchanged(run, master, masterBefore, h)
        if findMaskIndex(after.settings[GROUPS], ops.correction_id) ~= nil then
            fail('readback_mismatch')
        end
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            mask = {deleted_correction_id = ops.correction_id, remaining = #(after.settings[GROUPS] or {})},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if action == 'mask_geom_create' then
        local groups = plainClone(before.settings[GROUPS] or {})
        local cid
        local comp = buildGeomComponent(ops, job.request_id, #groups + 1)
        if ops.target_correction_id ~= nil then
            local idx = findMaskIndex(groups, ops.target_correction_id)
            if not idx then fail('mask_not_found') end
            cid = ops.target_correction_id
            local target = groups[idx]
            if type(target.CorrectionMasks) ~= 'table' then
                target.CorrectionMasks = {}
            end
            target.CorrectionMasks[#target.CorrectionMasks + 1] = comp
            if ops.params ~= nil then
                for k, v in pairs(ops.params) do target[k] = v end
            end
        else
            cid = makeId('corr', job.request_id, #groups + 1)
            local corrUuid = makeUuid('corrid', job.request_id, #groups + 1)
            local entry = {
                What = 'Correction',
                CorrectionActive = true,
                CorrectionAmount = 1,
                CorrectionID = corrUuid,
                CorrectionName = ops.name or ops.mask_type,
                CorrectionSyncID = cid,
                CorrectionMasks = {comp},
            }
            for k, v in pairs(ops.params or {}) do entry[k] = v end
            groups[#groups + 1] = entry
        end
        run.mayHaveWritten = true
        local status = run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Mask Geom Create', function()
            run:invoke(ref.photo, 'applyDevelopSettings', {
                EnableMaskGroupBasedCorrections = true,
                [GROUPS] = groups,
            })
        end, {timeout = 5, asynchronous = false})
        if status ~= 'executed' then fail('write_gate_busy') end
        local after = run:readPhoto(ref)
        shared.verifyMasterUnchanged(run, master, masterBefore, h)
        local afterIdx = findMaskIndex(after.settings[GROUPS], cid)
        if not afterIdx then fail('readback_mismatch') end
        local actual = after.settings[GROUPS][afterIdx]
        for k, v in pairs(ops.params or {}) do
            if not approxEq(actual[k], v, 1e-4) then fail('readback_mismatch') end
        end
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            mask = {
                correction_id = cid,
                mask_type = ops.mask_type,
                sub_op = ops.sub_op or 'add',
                name = actual.CorrectionName or '',
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if action == 'vc_rename' then
        h.protect({copy_name = ops.copy_name})
        run.mayHaveWritten = true
        local status = run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Rename VC', function()
            run:invoke(ref.photo, 'setRawMetadata', 'copyName', ops.copy_name)
        end, {timeout = 5, asynchronous = false})
        if status ~= 'executed' then fail('write_gate_busy') end
        local after = run:readPhoto(ref)
        shared.verifyMasterUnchanged(run, master, masterBefore, h)
        local actualName = ''
        local okc, val = run.tasks.pcall(function() return ref.photo:getFormattedMetadata('copyName') end)
        if okc and type(val) == 'string' then actualName = val end
        if actualName ~= ops.copy_name then fail('readback_mismatch') end
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            copy = {copy_name = actualName, is_virtual_copy = true},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if action == 'sync_settings' then
        local patch = filterSettingsForModules(before.settings, ops.modules)
        if next(patch) == nil then fail('invalid_params') end
        local prefix = ops.copy_prefix or ('Palantir Sync ' .. job.request_id:sub(1, 10))
        h.protect({copy_name = prefix})
        local synced = Json.array()
        local failedCount = 0
        for _, tpath in ipairs(ops.target_paths) do
            run:unexpired()
            local targetPhoto = run:invoke(ref.catalog, 'findPhotoByPath', tpath)
            if not targetPhoto then
                synced[#synced + 1] = {path = tpath, ok = false, code = 'target_not_found'}
                failedCount = failedCount + 1
            else
                local tMaster = run:invoke(targetPhoto, 'getRawMetadata', 'masterPhoto') or targetPhoto
                local tMasterBefore = run:invoke(tMaster, 'getDevelopSettings')
                local vc = nil
                run.mayHaveWritten = true
                local st = run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Sync Settings', function()
                    run:invoke(ref.catalog, 'setSelectedPhotos', tMaster, {tMaster})
                    local created = run:invoke(ref.catalog, 'createVirtualCopies', prefix)
                    if type(created) == 'table' and created[1] then
                        vc = created[1]
                        run:invoke(vc, 'applyDevelopSettings', patch)
                    end
                end, {timeout = 10, asynchronous = false})
                if st ~= 'executed' or not vc then
                    synced[#synced + 1] = {path = tpath, ok = false, code = 'sync_write_failed'}
                    failedCount = failedCount + 1
                else
                    local tMasterAfter = run:invoke(tMaster, 'getDevelopSettings')
                    if not h.equal(tMasterBefore, tMasterAfter) then
                        fail('master_modified')
                    end
                    synced[#synced + 1] = {path = tpath, ok = true, copy_name = prefix}
                end
            end
        end
        -- Restore original active working photo selection
        run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir Restore Selection', function()
            run:invoke(ref.catalog, 'setSelectedPhotos', ref.photo, {ref.photo})
        end, {timeout = 5, asynchronous = false})
        local after = run:readPhoto(ref)
        shared.verifyMasterUnchanged(run, master, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = (#synced > failedCount), sdk_verified = true,
            sync = {modules = ops.modules, total = #synced, failed = failedCount, results = synced},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    fail('invalid_job')
end

return M
