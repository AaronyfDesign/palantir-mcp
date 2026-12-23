-- Extended Lightroom Classic SDK foundation operations for Palantír MCP & Studio:
--   preset_list  : enumerate installed Develop Presets (read-only)
--   crop_apply   : apply or reset Crop & Straighten on a working virtual copy
--   profile_apply: apply CameraProfile and/or creative Look on a working virtual copy
--   preset_apply : apply a named/UUID Develop Preset on a working virtual copy
--   metadata_set : set rating / pickStatus / colorNameForLabel with readback verification
--   export_image : export final JPEG/TIFF via LrExportSession into an authorized directory
local Json = require 'Json'
local Params = require 'Params'

local M = {}

M.ACTIONS = {
    preset_list = true,
    crop_apply = true,
    profile_apply = true,
    preset_apply = true,
    metadata_set = true,
    export_image = true,
    mask_edit = true,
    mask_delete = true,
    mask_geom_create = true,
    wb_preset = true,
    auto_tone = true,
    reset_develop = true,
    rotate_flip = true,
    upright_apply = true,
    panel_toggle = true,
    hdr_apply = true,
    vc_list = true,
    vc_rename = true,
    sync_settings = true,
}

M.EXTRA_ACTIONS = {
    mask_edit = true,
    mask_delete = true,
    mask_geom_create = true,
    vc_list = true,
    vc_rename = true,
    sync_settings = true,
}

M.WRITE_ACTIONS = {
    crop_apply = true,
    profile_apply = true,
    preset_apply = true,
    metadata_set = true,
    export_image = true,
    mask_edit = true,
    mask_delete = true,
    mask_geom_create = true,
    wb_preset = true,
    auto_tone = true,
    reset_develop = true,
    rotate_flip = true,
    upright_apply = true,
    panel_toggle = true,
    hdr_apply = true,
    vc_rename = true,
    sync_settings = true,
}

M.TOKEN_ACTIONS = {
    crop_apply = true,
    profile_apply = true,
    preset_apply = true,
    metadata_set = true,
    mask_edit = true,
    mask_delete = true,
    mask_geom_create = true,
    wb_preset = true,
    auto_tone = true,
    reset_develop = true,
    rotate_flip = true,
    upright_apply = true,
    panel_toggle = true,
    hdr_apply = true,
    vc_rename = true,
    sync_settings = true,
}

local VALID_COLORS = {
    red = true, yellow = true, green = true, blue = true, purple = true, none = true,
}
local VALID_FORMATS = {JPEG = true, TIFF = true}
local VALID_COLOR_SPACES = {sRGB = true, AdobeRGB = true, ProPhotoRGB = true, DisplayP3 = true}
local VALID_WB = {
    ['As Shot'] = true, Auto = true, Daylight = true, Cloudy = true,
    Shade = true, Tungsten = true, Fluorescent = true, Flash = true, Custom = true,
}
local VALID_ROTATE_FLIP = {
    rotate_left = true, rotate_right = true, flip_horizontal = true, flip_vertical = true,
}
local ORIENT_NEXT = {
    rotate_right = {AB='BC', BC='CD', CD='DA', DA='AB', BA='AD', AD='DC', DC='CB', CB='BA'},
    rotate_left = {AB='DA', DA='CD', CD='BC', BC='AB', BA='CB', CB='DC', DC='AD', AD='BA'},
    flip_horizontal = {AB='BA', BA='AB', BC='CB', CB='BC', CD='DC', DC='CD', DA='AD', AD='DA'},
    flip_vertical = {AB='DC', DC='AB', BC='AD', AD='BC', CD='BA', BA='CD', DA='CB', CB='DA'},
}
local VALID_PANELS = {
    EnableToneCurve = true,
    EnableColorAdjustments = true,
    EnableDetail = true,
    EnableLensCorrections = true,
    EnableTransform = true,
    EnableEffects = true,
    EnableCalibration = true,
    EnableGrayscaleMix = true,
    EnableSplitToning = true,
    EnableMaskGroupBasedCorrections = true,
}
local SDR_KEYS = {
    SDRBlend = true, SDRBrightness = true, SDRContrast = true,
    SDRHighlights = true, SDRShadows = true, SDRWhites = true, SDRClarity = true,
}
local MAX_PRESETS = 500

local function object(v)
    return type(v) == 'table' and v ~= Json.null and not Json.isArray(v)
end

local function text(v, maxLen)
    if type(v) ~= 'string' or #v == 0 or #v > (maxLen or 256) then return false end
    if v:find('[%z\1-\31\127]') then return false end
    return true
end

local function onlyKeys(t, allowed)
    for k in pairs(t) do
        if not allowed[k] then return false end
    end
    return true
end

local function finite(v)
    return Params.finite(v)
end

function M.isAction(action)
    return type(action) == 'string' and M.ACTIONS[action] == true
end

function M.isWriteAction(action)
    return type(action) == 'string' and M.WRITE_ACTIONS[action] == true
end

function M.needsToken(action)
    return type(action) == 'string' and M.TOKEN_ACTIONS[action] == true
end

function M.validateOps(action, ops)
    if M.EXTRA_ACTIONS[action] then
        return require('LrOpsExtra').validateOps(action, ops)
    end
    if action == 'preset_list' then
        if ops == nil then return true end
        if not object(ops) or not onlyKeys(ops, {query=true, limit=true}) then return false end
        if ops.query ~= nil and type(ops.query) ~= 'string' then return false end
        if ops.limit ~= nil and (not finite(ops.limit) or ops.limit % 1 ~= 0 or ops.limit < 1 or ops.limit > MAX_PRESETS) then
            return false
        end
        return true
    end
    if not object(ops) then return false end

    if action == 'crop_apply' then
        local allowed = {
            reset=true, CropTop=true, CropLeft=true, CropBottom=true, CropRight=true,
            CropAngle=true, CropConstrainToWarp=true,
        }
        if not onlyKeys(ops, allowed) then return false end
        if ops.reset ~= nil then
            if type(ops.reset) ~= 'boolean' then return false end
            if ops.reset == true then
                for k in pairs(ops) do if k ~= 'reset' then return false end end
                return true
            end
        end
        local hasAny = false
        for _, key in ipairs({'CropTop', 'CropLeft', 'CropBottom', 'CropRight'}) do
            if ops[key] ~= nil then
                hasAny = true
                if not finite(ops[key]) or ops[key] < 0 or ops[key] > 1 then return false end
            end
        end
        if ops.CropLeft ~= nil and ops.CropRight ~= nil and ops.CropLeft >= ops.CropRight then return false end
        if ops.CropTop ~= nil and ops.CropBottom ~= nil and ops.CropTop >= ops.CropBottom then return false end
        if ops.CropAngle ~= nil then
            hasAny = true
            if not finite(ops.CropAngle) or ops.CropAngle < -45 or ops.CropAngle > 45 then return false end
        end
        if ops.CropConstrainToWarp ~= nil then
            hasAny = true
            if not finite(ops.CropConstrainToWarp) or (ops.CropConstrainToWarp ~= 0 and ops.CropConstrainToWarp ~= 1) then
                return false
            end
        end
        return hasAny
    end

    if action == 'profile_apply' then
        if not onlyKeys(ops, {CameraProfile=true, Look=true}) then return false end
        if ops.CameraProfile == nil and ops.Look == nil then return false end
        if ops.CameraProfile ~= nil and not text(ops.CameraProfile, 128) then return false end
        if ops.Look ~= nil then
            if not object(ops.Look) or not onlyKeys(ops.Look, {Name=true, Amount=true}) then return false end
            if not text(ops.Look.Name, 128) then return false end
            if ops.Look.Amount ~= nil and (not finite(ops.Look.Amount) or ops.Look.Amount < 0 or ops.Look.Amount > 200) then
                return false
            end
        end
        return true
    end

    if action == 'preset_apply' then
        if not onlyKeys(ops, {uuid=true, name=true}) then return false end
        if ops.uuid == nil and ops.name == nil then return false end
        if ops.uuid ~= nil and not text(ops.uuid, 128) then return false end
        if ops.name ~= nil and not text(ops.name, 128) then return false end
        return true
    end

    if action == 'metadata_set' then
        if not onlyKeys(ops, {rating=true, pickStatus=true, colorNameForLabel=true}) then return false end
        if ops.rating == nil and ops.pickStatus == nil and ops.colorNameForLabel == nil then return false end
        if ops.rating ~= nil then
            if not finite(ops.rating) or ops.rating % 1 ~= 0 or ops.rating < 0 or ops.rating > 5 then return false end
        end
        if ops.pickStatus ~= nil then
            if not finite(ops.pickStatus) or (ops.pickStatus ~= -1 and ops.pickStatus ~= 0 and ops.pickStatus ~= 1) then
                return false
            end
        end
        if ops.colorNameForLabel ~= nil then
            if type(ops.colorNameForLabel) ~= 'string' or not VALID_COLORS[ops.colorNameForLabel] then return false end
        end
        return true
    end

    if action == 'export_image' then
        local allowed = {
            output_dir=true, filename_stem=true, format=true, quality=true,
            color_space=true, max_edge=true, overwrite=true,
        }
        if not onlyKeys(ops, allowed) then return false end
        if not text(ops.output_dir, 4096) or not text(ops.filename_stem, 128) then return false end
        if ops.filename_stem:find('[/\\:]') or ops.filename_stem == '.' or ops.filename_stem == '..' then
            return false
        end
        if type(ops.format) ~= 'string' or not VALID_FORMATS[ops.format] then return false end
        if ops.quality ~= nil and (not finite(ops.quality) or ops.quality < 0.1 or ops.quality > 1.0) then
            return false
        end
        if ops.color_space ~= nil and (type(ops.color_space) ~= 'string' or not VALID_COLOR_SPACES[ops.color_space]) then
            return false
        end
        if ops.max_edge ~= nil and (not finite(ops.max_edge) or ops.max_edge % 1 ~= 0
            or ops.max_edge < 256 or ops.max_edge > 8192) then return false end
        if ops.overwrite ~= nil and type(ops.overwrite) ~= 'boolean' then return false end
        return true
    end

    if action == 'wb_preset' then
        return onlyKeys(ops, {WhiteBalance=true})
            and type(ops.WhiteBalance) == 'string' and VALID_WB[ops.WhiteBalance] == true
    end

    if action == 'auto_tone' or action == 'reset_develop' then
        return ops == nil or (object(ops) and next(ops) == nil)
    end

    if action == 'rotate_flip' then
        return onlyKeys(ops, {op=true}) and type(ops.op) == 'string' and VALID_ROTATE_FLIP[ops.op] == true
    end

    if action == 'upright_apply' then
        if not onlyKeys(ops, {PerspectiveUpright=true, CropConstrainToWarp=true}) then return false end
        if not finite(ops.PerspectiveUpright) or ops.PerspectiveUpright % 1 ~= 0
            or ops.PerspectiveUpright < 0 or ops.PerspectiveUpright > 4 then return false end
        if ops.CropConstrainToWarp ~= nil and (not finite(ops.CropConstrainToWarp)
            or (ops.CropConstrainToWarp ~= 0 and ops.CropConstrainToWarp ~= 1)) then return false end
        return true
    end

    if action == 'panel_toggle' then
        if next(ops) == nil then return false end
        for k, v in pairs(ops) do
            if not VALID_PANELS[k] or type(v) ~= 'boolean' then return false end
        end
        return true
    end

    if action == 'hdr_apply' then
        local allowed = {
            HDREditMode=true, HDRMaxValue=true,
            SDRBlend=true, SDRBrightness=true, SDRContrast=true,
            SDRHighlights=true, SDRShadows=true, SDRWhites=true, SDRClarity=true,
        }
        if not onlyKeys(ops, allowed) or next(ops) == nil then return false end
        if ops.HDREditMode ~= nil and (not finite(ops.HDREditMode)
            or (ops.HDREditMode ~= 0 and ops.HDREditMode ~= 1)) then return false end
        if ops.HDRMaxValue ~= nil and (not finite(ops.HDRMaxValue)
            or ops.HDRMaxValue < 1.0 or ops.HDRMaxValue > 4.0) then return false end
        for k in pairs(SDR_KEYS) do
            if ops[k] ~= nil and (not finite(ops[k]) or ops[k] < -100 or ops[k] > 100) then
                return false
            end
        end
        return true
    end

    return false
end

function M.validateJob(job)
    if not object(job) or job.protocol ~= 1 or not text(job.instance_id)
        or not text(job.request_id) or not M.isAction(job.action) then
        return false
    end
    if not text(job.server_epoch) and not finite(job.server_epoch) then return false end
    local allowed = {
        protocol=true, instance_id=true, server_epoch=true, request_id=true, action=true, ops=true,
    }
    if job.action ~= 'preset_list' then
        allowed.path = true
        if not text(job.path, 4096) then return false end
    end
    if M.needsToken(job.action) then
        allowed.expected_token = true
        if not text(job.expected_token, 1024) then return false end
    end
    if job.action == 'auto_tone' or job.action == 'reset_develop' then
        -- allow omitted ops for zero-arg quick actions
        if job.ops ~= nil and (not object(job.ops) or next(job.ops) ~= nil) then return false end
    end
    if not onlyKeys(job, allowed) then return false end
    if (job.action == 'auto_tone' or job.action == 'reset_develop') and job.ops == nil then
        return true
    end
    return M.validateOps(job.action, job.ops)
end

local function listPresets(run, ops)
    local folders = run:call(run.application.developPresetFolders)
    local query = (ops and type(ops.query) == 'string') and ops.query:lower() or ''
    local limit = (ops and ops.limit) or MAX_PRESETS
    local items = Json.array()
    if type(folders) == 'table' then
        for _, folder in ipairs(folders) do
            local fname = ''
            if type(folder.getName) == 'function' then
                fname = tostring(run:invoke(folder, 'getName') or '')
            end
            local presets = (type(folder.getDevelopPresets) == 'function')
                and run:invoke(folder, 'getDevelopPresets') or {}
            if type(presets) == 'table' then
                for _, preset in ipairs(presets) do
                    local pname = (type(preset.getName) == 'function')
                        and tostring(run:invoke(preset, 'getName') or '') or ''
                    local puuid = (type(preset.getUuid) == 'function')
                        and tostring(run:invoke(preset, 'getUuid') or '') or ''
                    if query == '' or pname:lower():find(query, 1, true) or fname:lower():find(query, 1, true) then
                        items[#items + 1] = {folder=fname, name=pname, uuid=puuid}
                        if #items >= limit then break end
                    end
                end
            end
            if #items >= limit then break end
        end
    end
    return {ok=true, code='ok', presets=items, count=#items}
end

local function findPreset(run, ops)
    if ops.uuid and type(run.application.developPresetByUuid) == 'function' then
        local found = run:call(run.application.developPresetByUuid, ops.uuid)
        if found ~= nil then return found end
    end
    local folders = run:call(run.application.developPresetFolders)
    if type(folders) ~= 'table' then return nil end
    local wantedName = ops.name and ops.name:lower() or nil
    for _, folder in ipairs(folders) do
        local presets = (type(folder.getDevelopPresets) == 'function')
            and run:invoke(folder, 'getDevelopPresets') or {}
        if type(presets) == 'table' then
            for _, preset in ipairs(presets) do
                local puuid = (type(preset.getUuid) == 'function')
                    and tostring(run:invoke(preset, 'getUuid') or '') or ''
                local pname = (type(preset.getName) == 'function')
                    and tostring(run:invoke(preset, 'getName') or '') or ''
                if (ops.uuid and puuid == ops.uuid) or (wantedName and pname:lower() == wantedName) then
                    return preset
                end
            end
        end
    end
    return nil
end

local function ensureWorkingPhoto(run, ref, before, h, job)
    -- If currently on a working virtual copy (already VC and not protected), reuse it.
    if ref.is_virtual_copy then
        h.protect(ref)
        return ref, before
    end
    -- Otherwise create a clean Palantir working virtual copy so master is NEVER mutated.
    local copyName = 'Palantir Ops ' .. tostring(job.request_id):sub(1, 16)
    h.protect({copy_name=copyName})
    local copies = run:invoke(ref.catalog, 'createVirtualCopies', copyName)
    if type(copies) ~= 'table' or #copies == 0 then h.fail('virtual_copy_failed') end
    local vcPhoto = copies[1]
    run:invoke(ref.catalog, 'setSelectedPhotos', vcPhoto, {vcPhoto})
    local vcRef = run:selection(true)
    if not vcRef.is_virtual_copy then h.fail('virtual_copy_failed') end
    local vcSnap = run:readPhoto(vcRef)
    return vcRef, vcSnap
end

local function runWriteTx(run, working, title, fn, h)
    local open, invoked, attempted = true, false, false
    local ok, status = run.tasks.pcall(function()
        return run:invoke(working.catalog, 'withWriteAccessDo', title, function()
            if not open then return end
            if invoked then h.fail('sdk_error') end
            invoked = true
            run:unexpired()
            run.mayHaveWritten, attempted = true, true
            fn()
        end, {timeout=0, asynchronous=false})
    end)
    open = false
    if not ok then error(status, 0) end
    if status ~= 'executed' or not attempted then h.fail('sdk_error') end
end

local function approxEq(a, b, eps)
    return finite(a) and finite(b) and math.abs(a - b) <= (eps or 1e-4)
end

function M.execute(run, job, baseline, h)
    if job.action == 'preset_list' then
        return listPresets(run, job.ops)
    end

    if job.action == 'export_image' then
        local ref = run:selection(false)
        if ref.path ~= job.path then h.fail('target_mismatch') end
        local ops = job.ops
        local ext = ops.format == 'TIFF' and '.tif' or '.jpg'
        local sep = ops.output_dir:find('\\', 1, true) and '\\' or '/'
        local cleanDir = ops.output_dir:gsub('[/\\]+$', '')
        local outPath = cleanDir .. sep .. ops.filename_stem .. ext
        if not ops.overwrite and run:call(run.files.exists, outPath) then
            h.fail('output_exists')
        end
        local LrExportSession = run:sdk('LrExportSession')
        local exportSettings = {
            export_destinationType = 'specificFolder',
            export_destinationPathPrefix = cleanDir,
            export_destinationPathSuffix = '',
            export_useSubfolder = false,
            LR_export_destinationType = 'specificFolder',
            LR_export_destinationPathPrefix = cleanDir,
            LR_export_destinationPathSuffix = '',
            LR_export_useSubfolder = false,
            LR_collisionHandling = ops.overwrite and 'overwrite' or 'skip',
            LR_renamingTokensOn = true,
            LR_tokens = '{{custom_token}}',
            LR_tokenCustomString = ops.filename_stem,
            LR_format = ops.format,
            LR_export_colorSpace = ops.color_space or 'sRGB',
            LR_outputSharpeningOn = false,
            LR_minimizeEmbeddedMetadata = false,
            LR_watermarking_enabled = false,
            LR_reimportExportedPhoto = false,
        }
        if ops.format == 'JPEG' then
            exportSettings.LR_export_quality = ops.quality or 0.92
            exportSettings.LR_jpeg_useLimitSize = false
        end
        if ops.max_edge then
            exportSettings.LR_size_doConstrain = true
            exportSettings.LR_size_resizeType = 'longEdge'
            exportSettings.LR_size_maxHeight = ops.max_edge
            exportSettings.LR_size_maxWidth = ops.max_edge
            exportSettings.LR_size_units = 'pixels'
            exportSettings.LR_size_doNotEnlarge = true
        end
        run.mayHaveWritten = true
        local session = run:call(LrExportSession, {
            photosToExport = {ref.photo},
            exportSettings = exportSettings,
        })
        run:invoke(session, 'doExportOnCurrentTask')
        if type(session.renditions) == 'function' then
            local iterator, state, key = session:renditions({stopOnError = true})
            local renderedCount = 0
            for _, rendition in iterator, state, key do
                renderedCount = renderedCount + 1
                if type(rendition.waitForRender) == 'function' then
                    local rendered, renderedPath = rendition:waitForRender()
                    if rendered ~= true then h.fail('export_failed') end
                    if type(renderedPath) == 'string' and #renderedPath > 0 then
                        outPath = renderedPath
                    end
                end
            end
            if renderedCount < 1 then h.fail('export_failed') end
        end
        if run:call(run.files.exists, outPath) ~= 'file' then
            h.fail('export_failed')
        end
        local sizeBytes = 0
        local f = io.open(outPath, 'rb')
        if f then
            sizeBytes = f:seek('end') or 0
            f:close()
        end
        return {
            ok = true,
            code = 'ok',
            output_path = outPath,
            format = ops.format,
            bytes = sizeBytes,
        }
    end

    if job.action == 'vc_list' then
        return require('LrOpsExtra').execute(run, job, baseline, h, {})
    end

    -- All remaining write actions require valid baseline token and exact path match.
    run.issuedAt = baseline.issuedAt
    run:unexpired()
    local before, source = run:stable(true)
    if before.path ~= job.path or before.path ~= baseline.snapshot.path then
        h.fail('target_mismatch')
    end
    if not h.sameState(before, baseline.snapshot) then
        h.fail('stale_snapshot')
    end

    if job.action == 'metadata_set' then
        h.protect(source)
        local ops = job.ops
        runWriteTx(run, source, 'Palantir metadata', function()
            if ops.rating ~= nil then
                run:invoke(source.photo, 'setRawMetadata', 'rating', ops.rating)
            end
            if ops.pickStatus ~= nil then
                run:invoke(source.photo, 'setRawMetadata', 'pickStatus', ops.pickStatus)
            end
            if ops.colorNameForLabel ~= nil then
                run:invoke(source.photo, 'setRawMetadata', 'colorNameForLabel', ops.colorNameForLabel)
            end
        end, h)
        local readback = {}
        if ops.rating ~= nil then
            readback.rating = run:invoke(source.photo, 'getRawMetadata', 'rating')
            if readback.rating ~= ops.rating then h.fail('readback_mismatch') end
        end
        if ops.pickStatus ~= nil then
            readback.pickStatus = run:invoke(source.photo, 'getRawMetadata', 'pickStatus')
            if readback.pickStatus ~= ops.pickStatus then h.fail('readback_mismatch') end
        end
        if ops.colorNameForLabel ~= nil then
            local gotColor = run:invoke(source.photo, 'getRawMetadata', 'colorNameForLabel')
            local normGot = (gotColor == nil or gotColor == '') and 'none' or gotColor
            readback.colorNameForLabel = normGot
            if normGot ~= ops.colorNameForLabel then h.fail('readback_mismatch') end
        end
        local after = run:readPhoto(source)
        return {
            ok = true,
            code = 'ok',
            changed = true,
            sdk_verified = true,
            metadata = readback,
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    -- All remaining write actions MUST target a working virtual copy (never master).
    local function verifyMasterUnchanged(r, mp, mb, helpers)
        if mp and mb and not helpers.equal(mb, r:invoke(mp, 'getDevelopSettings')) then
            helpers.fail('master_modified')
        end
    end

    if M.EXTRA_ACTIONS[job.action] then
        local shared = {
            ensureWorkingPhoto = function(r, j, _base, helpers)
                local mp = source.is_virtual_copy and r:invoke(source.photo, 'getRawMetadata', 'masterPhoto') or source.photo
                local mb = mp and r:invoke(mp, 'getDevelopSettings') or nil
                local w, _ = ensureWorkingPhoto(r, source, before, helpers, j)
                local wSnap = r:readPhoto(w)
                return wSnap, w, mp, mb
            end,
            verifyMasterUnchanged = verifyMasterUnchanged,
        }
        return require('LrOpsExtra').execute(run, job, baseline, h, shared)
    end

    local masterPhoto = source.is_virtual_copy and run:invoke(source.photo, 'getRawMetadata', 'masterPhoto') or source.photo
    local masterBefore = masterPhoto and run:invoke(masterPhoto, 'getDevelopSettings') or nil
    local working, _ = ensureWorkingPhoto(run, source, before, h, job)

    if job.action == 'crop_apply' then
        local ops = job.ops
        local patch = {}
        if ops.reset == true then
            patch.HasCrop = false
            patch.CropTop = 0
            patch.CropLeft = 0
            patch.CropBottom = 1
            patch.CropRight = 1
            patch.CropAngle = 0
        else
            patch.HasCrop = true
            for _, k in ipairs({'CropTop', 'CropLeft', 'CropBottom', 'CropRight', 'CropAngle', 'CropConstrainToWarp'}) do
                if ops[k] ~= nil then patch[k] = ops[k] end
            end
        end
        runWriteTx(run, working, 'Palantir crop', function()
            run:invoke(working.photo, 'applyDevelopSettings', patch)
        end, h)
        local after = run:readPhoto(working)
        local s = after.settings
        if ops.reset == true then
            if s.HasCrop == true then h.fail('readback_mismatch') end
        else
            for _, k in ipairs({'CropTop', 'CropLeft', 'CropBottom', 'CropRight', 'CropAngle'}) do
                if ops[k] ~= nil and not approxEq(s[k], ops[k], 1e-3) then
                    h.fail('readback_mismatch')
                end
            end
        end
        if masterPhoto and masterBefore and not h.equal(masterBefore, run:invoke(masterPhoto, 'getDevelopSettings')) then
            h.fail('master_modified')
        end
        return {
            ok = true,
            code = 'ok',
            changed = true,
            sdk_verified = true,
            crop = {
                HasCrop = s.HasCrop == true,
                CropTop = s.CropTop,
                CropLeft = s.CropLeft,
                CropBottom = s.CropBottom,
                CropRight = s.CropRight,
                CropAngle = s.CropAngle,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'profile_apply' then
        local ops = job.ops
        local patch = {}
        if ops.CameraProfile ~= nil then patch.CameraProfile = ops.CameraProfile end
        if ops.Look ~= nil then
            patch.Look = {Name = ops.Look.Name}
            if ops.Look.Amount ~= nil then patch.Look.Amount = ops.Look.Amount end
        end
        runWriteTx(run, working, 'Palantir profile', function()
            run:invoke(working.photo, 'applyDevelopSettings', patch)
        end, h)
        local after = run:readPhoto(working)
        local s = after.settings
        if ops.CameraProfile ~= nil and ops.Look == nil then
            local lookName = type(s.Look) == 'table' and s.Look.Name or nil
            if s.CameraProfile ~= ops.CameraProfile and lookName ~= ops.CameraProfile then
                local fallback = {Look = {Name = ops.CameraProfile}}
                if before.settings.CameraProfile ~= nil then
                    fallback.CameraProfile = before.settings.CameraProfile
                end
                runWriteTx(run, working, 'Palantir profile look fallback', function()
                    run:invoke(working.photo, 'applyDevelopSettings', fallback)
                end, h)
                after = run:readPhoto(working)
                s = after.settings
            end
        end
        if ops.CameraProfile ~= nil then
            local lookName = type(s.Look) == 'table' and s.Look.Name or nil
            if s.CameraProfile ~= ops.CameraProfile and lookName ~= ops.CameraProfile then
                h.fail('readback_mismatch')
            end
        end
        if ops.Look ~= nil then
            local gotName = type(s.Look) == 'table' and s.Look.Name or s.Look
            if gotName ~= ops.Look.Name then h.fail('readback_mismatch') end
        end
        if masterPhoto and masterBefore and not h.equal(masterBefore, run:invoke(masterPhoto, 'getDevelopSettings')) then
            h.fail('master_modified')
        end
        after.profile_observations = Params.profileObservations(after.settings)
        return {
            ok = true,
            code = 'ok',
            changed = true,
            sdk_verified = true,
            profile = {
                CameraProfile = s.CameraProfile,
                Look = s.Look,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'preset_apply' then
        local preset = findPreset(run, job.ops)
        if preset == nil then h.fail('preset_not_found') end
        local pname = (type(preset.getName) == 'function')
            and tostring(run:invoke(preset, 'getName') or '') or (job.ops.name or '')
        local puuid = (type(preset.getUuid) == 'function')
            and tostring(run:invoke(preset, 'getUuid') or '') or (job.ops.uuid or '')
        runWriteTx(run, working, 'Palantir preset', function()
            run:invoke(working.photo, 'applyDevelopPreset', preset, rawget(_G, '_PLUGIN'))
        end, h)
        local after = run:readPhoto(working)
        if masterPhoto and masterBefore and not h.equal(masterBefore, run:invoke(masterPhoto, 'getDevelopSettings')) then
            h.fail('master_modified')
        end
        return {
            ok = true,
            code = 'ok',
            changed = true,
            sdk_verified = true,
            preset = {name = pname, uuid = puuid},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'wb_preset' then
        local wb = job.ops.WhiteBalance
        runWriteTx(run, working, 'Palantir WB preset', function()
            run:invoke(working.photo, 'applyDevelopSettings', {WhiteBalance = wb})
        end, h)
        local after = run:readPhoto(working)
        if after.settings.WhiteBalance ~= wb then h.fail('readback_mismatch') end
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            wb = {
                WhiteBalance = after.settings.WhiteBalance,
                Temperature = after.settings.Temperature,
                Tint = after.settings.Tint,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'auto_tone' then
        local ctrl = run:sdk('LrDevelopController')
        if type(ctrl.setAutoTone) ~= 'function' then h.fail('sdk_unavailable') end
        local appView = run:sdk('LrApplicationView')
        if type(appView.getCurrentModuleName) == 'function'
            and run:call(appView.getCurrentModuleName) ~= 'develop' then
            h.fail('module_not_ready')
        end
        run.mayHaveWritten = true
        run:call(ctrl.setAutoTone)
        local after = run:readPhoto(working)
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            tone = {
                Exposure2012 = after.settings.Exposure2012,
                Contrast2012 = after.settings.Contrast2012,
                Highlights2012 = after.settings.Highlights2012,
                Shadows2012 = after.settings.Shadows2012,
                Whites2012 = after.settings.Whites2012,
                Blacks2012 = after.settings.Blacks2012,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'reset_develop' then
        local ctrl = run:sdk('LrDevelopController')
        if type(ctrl.resetAllDevelopAdjustments) ~= 'function' then h.fail('sdk_unavailable') end
        local appView = run:sdk('LrApplicationView')
        if type(appView.getCurrentModuleName) == 'function'
            and run:call(appView.getCurrentModuleName) ~= 'develop' then
            h.fail('module_not_ready')
        end
        run.mayHaveWritten = true
        run:call(ctrl.resetAllDevelopAdjustments)
        local after = run:readPhoto(working)
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            reset = {cleared = true},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'rotate_flip' then
        local op = job.ops.op
        local nativeMethod = op == 'rotate_left' and 'rotateLeft'
            or op == 'rotate_right' and 'rotateRight' or nil
        if nativeMethod and type(working.photo[nativeMethod]) == 'function' then
            local okBeforeDim, beforeDim = run.tasks.pcall(function()
                return working.photo:getRawMetadata('croppedDimensions')
            end)
            runWriteTx(run, working, 'Palantir rotate/flip', function()
                run:invoke(working.photo, nativeMethod)
            end, h)
            local after = run:readPhoto(working)
            local okAfterDim, afterDim = run.tasks.pcall(function()
                return working.photo:getRawMetadata('croppedDimensions')
            end)
            if okBeforeDim and okAfterDim and type(beforeDim) == 'table' and type(afterDim) == 'table'
                and finite(beforeDim.width) and finite(beforeDim.height)
                and finite(afterDim.width) and finite(afterDim.height)
                and beforeDim.width ~= beforeDim.height then
                if afterDim.width ~= beforeDim.height or afterDim.height ~= beforeDim.width then
                    h.fail('readback_mismatch')
                end
            elseif before.settings.orientation ~= nil
                and after.settings.orientation == before.settings.orientation then
                h.fail('readback_mismatch')
            end
            verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
            return {
                ok = true, code = 'ok', changed = true, sdk_verified = true,
                transform = {
                    op = op,
                    method = nativeMethod,
                    before = before.settings.orientation,
                    orientation = after.settings.orientation,
                    dimensions_before = okBeforeDim and beforeDim or nil,
                    dimensions_after = okAfterDim and afterDim or nil,
                },
                snapshot = run:issue(after, job.server_epoch),
            }
        end
        local curOrient = before.settings.orientation or 'AB'
        local nextOrient = (ORIENT_NEXT[op] or {})[curOrient]
        if not nextOrient then h.fail('invalid_params') end
        runWriteTx(run, working, 'Palantir rotate/flip', function()
            run:invoke(working.photo, 'applyDevelopSettings', {orientation = nextOrient})
        end, h)
        local after = run:readPhoto(working)
        if after.settings.orientation ~= nextOrient then
            if before.settings.orientation == nil and after.settings.orientation == nil then
                h.fail('sdk_unavailable')
            end
            h.fail('readback_mismatch')
        end
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            transform = {op = op, before = curOrient, orientation = after.settings.orientation},
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'upright_apply' then
        local ops = job.ops
        local patch = {
            EnableTransform = true,
            PerspectiveUpright = ops.PerspectiveUpright,
        }
        if ops.CropConstrainToWarp ~= nil then
            patch.CropConstrainToWarp = ops.CropConstrainToWarp
        end
        runWriteTx(run, working, 'Palantir upright', function()
            run:invoke(working.photo, 'applyDevelopSettings', patch)
        end, h)
        local after = run:readPhoto(working)
        if after.settings.PerspectiveUpright ~= ops.PerspectiveUpright then
            h.fail('readback_mismatch')
        end
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            upright = {
                PerspectiveUpright = after.settings.PerspectiveUpright,
                CropConstrainToWarp = after.settings.CropConstrainToWarp,
            },
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'panel_toggle' then
        local patch = {}
        for k, v in pairs(job.ops) do patch[k] = v end
        runWriteTx(run, working, 'Palantir panel toggle', function()
            run:invoke(working.photo, 'applyDevelopSettings', patch)
        end, h)
        local after = run:readPhoto(working)
        local readback = {}
        for k, v in pairs(job.ops) do
            readback[k] = after.settings[k]
            if after.settings[k] ~= v then h.fail('readback_mismatch') end
        end
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            panels = readback,
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    if job.action == 'hdr_apply' then
        local patch = {}
        for k, v in pairs(job.ops) do patch[k] = v end
        runWriteTx(run, working, 'Palantir HDR edit', function()
            run:invoke(working.photo, 'applyDevelopSettings', patch)
        end, h)
        local after = run:readPhoto(working)
        local readback = {}
        for k, v in pairs(job.ops) do
            readback[k] = after.settings[k]
            if not approxEq(after.settings[k], v, 1e-2) then h.fail('readback_mismatch') end
        end
        verifyMasterUnchanged(run, masterPhoto, masterBefore, h)
        return {
            ok = true, code = 'ok', changed = true, sdk_verified = true,
            hdr = readback,
            snapshot = run:issue(after, job.server_epoch),
        }
    end

    h.fail('invalid_job')
end

return M
