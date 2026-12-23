local root = arg[0]:match('^(.+)/tests/lua/[^/]+$') or '.'
package.path = root .. '/plugins/LRDevelopAgent.lrplugin/?.lua;' .. package.path

local LrOps = require 'LrOps'
local Json = require 'Json'

local passed = 0
local function test(name, fn)
    fn()
    passed = passed + 1
end

local function makeMockRun(opts)
    opts = opts or {}
    local masterSettings = {
        Exposure2012 = 0, HasCrop = false, CropTop = 0, CropLeft = 0, CropBottom = 1, CropRight = 1, CropAngle = 0,
        CameraProfile = 'Adobe Color', WhiteBalance = 'As Shot', orientation = 'AB',
        PerspectiveUpright = 0, HDREditMode = 0, HDRMaxValue = 2.0, EnableToneCurve = true,
    }
    local vcSettings = {
        Exposure2012 = 0, HasCrop = false, CropTop = 0, CropLeft = 0, CropBottom = 1, CropRight = 1, CropAngle = 0,
        CameraProfile = 'Adobe Color', WhiteBalance = 'As Shot', orientation = 'AB',
        PerspectiveUpright = 0, HDREditMode = 0, HDRMaxValue = 2.0, EnableToneCurve = true,
        MaskGroupBasedCorrections = opts.initialMasks or Json.array(),
    }
    local rawMeta = {rating = 0, pickStatus = 0, colorNameForLabel = '', copyName = 'Palantir Ops r1'}
    local isVc = opts.startAsVc == true
    local masterPhoto, vcPhoto
    local syncedMasterSettings = {Exposure2012 = 0, Contrast2012 = 0}
    local syncedVcSettings = {}
    local syncedTargetPhoto = {
        getDevelopSettings = function()
            local c = {}
            for k, v in pairs(syncedMasterSettings) do c[k] = v end
            return c
        end,
        applyDevelopSettings = function(_, patch)
            for k, v in pairs(patch) do syncedMasterSettings[k] = v end
        end,
        getRawMetadata = function(_, k)
            if k == 'masterPhoto' then return nil end
            if k == 'uuid' then return 'uuid-target-master' end
            return nil
        end,
    }
    local syncedVcPhoto = {
        getDevelopSettings = function() return syncedVcSettings end,
        applyDevelopSettings = function(_, patch)
            for k, v in pairs(patch) do syncedVcSettings[k] = v end
        end,
    }

    masterPhoto = {
        getDevelopSettings = function()
            local c = {}
            for k, v in pairs(masterSettings) do c[k] = v end
            return c
        end,
        applyDevelopSettings = function(_, patch)
            for k, v in pairs(patch) do masterSettings[k] = v end
        end,
        getRawMetadata = function(_, k)
            if k == 'masterPhoto' then return nil end
            if k == 'virtualCopies' then return isVc and {vcPhoto} or {} end
            if k == 'uuid' then return 'uuid-master-1' end
            return rawMeta[k]
        end,
        getFormattedMetadata = function() return '' end,
        setRawMetadata = function(_, k, v) rawMeta[k] = v end,
    }
    vcPhoto = {
        getDevelopSettings = function()
            local c = {}
            for k, v in pairs(vcSettings) do c[k] = v end
            return c
        end,
        applyDevelopSettings = function(_, patch)
            if opts.failReadback then return end
            for k, v in pairs(patch) do vcSettings[k] = v end
        end,
        applyDevelopPreset = function(_, preset)
            vcSettings.Exposure2012 = 0.65
            vcSettings._lastPreset = preset:getName()
        end,
        getRawMetadata = function(_, k)
            if k == 'masterPhoto' then return masterPhoto end
            if k == 'uuid' then return 'uuid-vc-1' end
            return rawMeta[k]
        end,
        getFormattedMetadata = function(_, k)
            if k == 'copyName' then return rawMeta.copyName end
            return ''
        end,
        setRawMetadata = function(_, k, v)
            if k == 'colorNameForLabel' and v == 'none' then
                rawMeta[k] = ''
            else
                rawMeta[k] = v
            end
        end,
    }

    local activePhoto = isVc and vcPhoto or masterPhoto
    local exportedFiles = {}
    local catalog = {
        withWriteAccessDo = function(_, _title, fn)
            fn()
            return 'executed'
        end,
        findPhotoByPath = function(_, p)
            if p == '/photos/DSC_0002.NEF' then return syncedTargetPhoto end
            return nil
        end,
        createVirtualCopies = function(_, _name)
            if activePhoto == syncedTargetPhoto then return {syncedVcPhoto} end
            isVc = true
            return {vcPhoto}
        end,
        setSelectedPhotos = function(_, p)
            activePhoto = p
        end,
    }
    local preset1 = {getName = function() return 'Portra 400 Warm' end, getUuid = function() return 'uuid-p400' end}
    local preset2 = {getName = function() return 'BW High Contrast' end, getUuid = function() return 'uuid-bw' end}
    local folder1 = {getName = function() return 'Film Looks' end, getDevelopPresets = function() return {preset1, preset2} end}

    local run = {
        mayHaveWritten = false,
        tasks = {pcall = pcall},
        application = {
            developPresetFolders = function() return {folder1} end,
            developPresetByUuid = function(u) return u == 'uuid-p400' and preset1 or nil end,
        },
        files = {
            exists = function(p) return exportedFiles[p] and 'file' or false end,
        },
        call = function(_, fn, ...) return fn(...) end,
        invoke = function(_, obj, m, ...) return obj[m](obj, ...) end,
        unexpired = function() end,
        sdk = function(_, name)
            if name == 'LrDevelopController' then
                return {
                    setAutoTone = function()
                        vcSettings.Exposure2012 = 0.42
                        vcSettings.Contrast2012 = 12
                    end,
                    resetAllDevelopAdjustments = function()
                        vcSettings.Exposure2012 = 0
                        vcSettings.Contrast2012 = 0
                    end,
                }
            end
            if name == 'LrApplicationView' then
                return {getCurrentModuleName = function() return opts.moduleName or 'develop' end}
            end
            if name == 'LrExportSession' then
                return function(spec)
                    local ext = spec.exportSettings.LR_format == 'TIFF' and '.tif' or '.jpg'
                    local stem = spec.exportSettings.LR_tokenCustomString or spec.exportSettings.LR_tokens
                    local out = spec.exportSettings.LR_export_destinationPathPrefix .. '/' .. stem .. ext
                    return {
                        doExportOnCurrentTask = function()
                            exportedFiles[out] = true
                            local f = assert(io.open(out, 'wb'))
                            f:write('FAKEJPEGDATA')
                            f:close()
                        end,
                        renditions = function()
                            local done = false
                            return function()
                                if done then return nil end
                                done = true
                                return 1, {
                                    waitForRender = function()
                                        return true, out
                                    end,
                                }
                            end
                        end,
                    }
                end
            end
            error('unexpected sdk: ' .. tostring(name))
        end,
        selection = function()
            return {
                catalog = catalog,
                photo = activePhoto,
                path = '/photos/DSC_0001.NEF',
                is_virtual_copy = isVc,
                copy_name = isVc and 'Palantir Ops r1' or '',
            }
        end,
        readPhoto = function(_, ref)
            return {
                path = ref.path,
                is_virtual_copy = ref.is_virtual_copy,
                copy_name = ref.copy_name,
                settings = ref.photo:getDevelopSettings(),
            }
        end,
        stable = function(self)
            local ref = self:selection()
            return self:readPhoto(ref), ref
        end,
        issue = function(_, snap)
            snap.expected_token = 'tok:next'
            return snap
        end,
    }
    local helpers = {
        fail = function(code) error({code = code}, 0) end,
        equal = function(a, b) return Json.encode(a) == Json.encode(b) end,
        protect = function(ref)
            if type(ref.copy_name) == 'string' and ref.copy_name:lower():find('final', 1, true) then
                error({code = 'protected_photo'}, 0)
            end
        end,
        sameState = function() return true end,
    }
    return run, helpers, masterSettings, vcSettings, syncedMasterSettings, syncedVcSettings
end

local function baseJob(action, ops)
    local j = {
        protocol = 1, instance_id = 'inst1', server_epoch = 'ep1', request_id = 'req1',
        action = action, ops = ops,
    }
    if action ~= 'preset_list' then j.path = '/photos/DSC_0001.NEF' end
    if LrOps.needsToken(action) then j.expected_token = 'tok:1' end
    return j
end

test('validateJob enforces bounds on crop, profile, preset, metadata, and export', function()
    assert(LrOps.validateJob(baseJob('preset_list', nil)))
    assert(LrOps.validateJob(baseJob('preset_list', {query='portra', limit=20})))
    assert(not LrOps.validateJob(baseJob('preset_list', {limit=0})))

    assert(LrOps.validateJob(baseJob('crop_apply', {CropTop=0.1, CropBottom=0.9, CropLeft=0.05, CropRight=0.95, CropAngle=-2.5})))
    assert(LrOps.validateJob(baseJob('crop_apply', {reset=true})))
    assert(not LrOps.validateJob(baseJob('crop_apply', {CropLeft=0.8, CropRight=0.2})))
    assert(not LrOps.validateJob(baseJob('crop_apply', {CropAngle=90})))

    assert(LrOps.validateJob(baseJob('profile_apply', {CameraProfile='Adobe Portrait', Look={Name='Modern 04', Amount=120}})))
    assert(not LrOps.validateJob(baseJob('profile_apply', {})))
    assert(not LrOps.validateJob(baseJob('profile_apply', {Look={Name='X', Amount=300}})))

    assert(LrOps.validateJob(baseJob('preset_apply', {name='Portra 400 Warm'})))
    assert(not LrOps.validateJob(baseJob('preset_apply', {})))

    assert(LrOps.validateJob(baseJob('metadata_set', {rating=4, pickStatus=1, colorNameForLabel='green'})))
    assert(not LrOps.validateJob(baseJob('metadata_set', {rating=6})))
    assert(not LrOps.validateJob(baseJob('metadata_set', {colorNameForLabel='magenta'})))

    assert(LrOps.validateJob(baseJob('export_image', {output_dir='/tmp', filename_stem='final_01', format='JPEG', quality=0.9, color_space='sRGB', max_edge=2048})))
    assert(not LrOps.validateJob(baseJob('export_image', {output_dir='/tmp', filename_stem='../escape', format='JPEG'})))
    assert(not LrOps.validateJob(baseJob('export_image', {output_dir='/tmp', filename_stem='ok', format='PNG'})))
end)

test('preset_list enumerates and filters installed develop presets', function()
    local run, h = makeMockRun()
    local res = LrOps.execute(run, baseJob('preset_list', {query='portra'}), nil, h)
    assert(res.ok and res.count == 1 and res.presets[1].uuid == 'uuid-p400')
end)

test('crop_apply creates working VC from master, writes crop, verifies readback, leaves master untouched', function()
    local run, h, master = makeMockRun({startAsVc=false})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('crop_apply', {CropTop=0.1, CropBottom=0.9, CropAngle=1.5}), baseline, h)
    assert(res.ok and res.sdk_verified and res.crop.HasCrop == true and res.crop.CropAngle == 1.5)
    assert(master.HasCrop == false and master.CropAngle == 0)
end)

test('profile_apply writes CameraProfile and Look onto working VC and checks readback', function()
    local run, h, master, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('profile_apply', {CameraProfile='Adobe Portrait', Look={Name='Artistic 02', Amount=80}}), baseline, h)
    assert(res.ok and res.profile.CameraProfile == 'Adobe Portrait' and vc.Look.Name == 'Artistic 02')
    assert(master.CameraProfile == 'Adobe Color')
end)

test('preset_apply resolves preset by name, applies on working VC, leaves master unchanged', function()
    local run, h, master, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('preset_apply', {name='Portra 400 Warm'}), baseline, h)
    assert(res.ok and res.preset.uuid == 'uuid-p400' and vc.Exposure2012 == 0.65)
    assert(master.Exposure2012 == 0)
end)

test('metadata_set updates rating, pickStatus, colorNameForLabel and verifies readback', function()
    local run, h = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('metadata_set', {rating=5, pickStatus=1, colorNameForLabel='yellow'}), baseline, h)
    assert(res.ok and res.metadata.rating == 5 and res.metadata.pickStatus == 1 and res.metadata.colorNameForLabel == 'yellow')
end)

test('export_image writes JPEG via LrExportSession and refuses overwrite when overwrite=false', function()
    local run, h = makeMockRun({startAsVc=true})
    local tmpOut = '/tmp/palantir_lrops_test_' .. tostring(os.time())
    os.execute('mkdir -p ' .. tmpOut)
    local job = baseJob('export_image', {output_dir=tmpOut, filename_stem='shot1', format='JPEG', quality=0.92, max_edge=2048})
    local res = LrOps.execute(run, job, nil, h)
    assert(res.ok and res.bytes == 12 and res.output_path == tmpOut .. '/shot1.jpg')
    local ok2, err2 = pcall(LrOps.execute, run, job, nil, h)
    assert(not ok2 and err2.code == 'output_exists')
    os.remove(tmpOut .. '/shot1.jpg')
    os.remove(tmpOut)
end)

test('metadata_set clears colorNameForLabel="none" even when LR returns empty string', function()
    local run, h = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('metadata_set', {colorNameForLabel='none'}), baseline, h)
    assert(res.ok and res.metadata.colorNameForLabel == 'none')
end)

test('mask_edit edits user-painted Brush (Mask/Paint) mask while preserving Dabs strokes', function()
    local brushMask = Json.array({{
        What = 'Correction',
        CorrectionSyncID = 'brush-cid-1',
        CorrectionActive = true,
        CorrectionName = '手绘画笔1',
        LocalExposure2012 = 0,
        CorrectionMasks = Json.array({{
            What = 'Mask/Paint',
            MaskActive = true,
            MaskInverted = false,
            Dabs = Json.array({'d 0.40 0.50', 'd 0.42 0.52'}),
        }}),
    }})
    local run, h, _, vc = makeMockRun({startAsVc=true, initialMasks=brushMask})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local res = LrOps.execute(run, baseJob('mask_edit', {
        correction_id = 'brush-cid-1',
        name = '皮肤提亮画笔',
        active = true,
        invert = true,
        params = {LocalExposure2012 = 0.35, LocalClarity2012 = -0.15},
    }), baseline, h)
    assert(res.ok and res.mask.name == '皮肤提亮画笔' and res.mask.inverted == true)
    local updated = vc.MaskGroupBasedCorrections[1]
    assert(updated.LocalExposure2012 == 0.35 and updated.LocalClarity2012 == -0.15)
    assert(updated.CorrectionMasks[1].What == 'Mask/Paint')
    assert(updated.CorrectionMasks[1].Dabs[1] == 'd 0.40 0.50')
    assert(updated.CorrectionMasks[1].MaskInverted == true)
end)

test('mask_geom_create creates linear/radial/range masks, boolean sub-mask, and mask_delete removes it', function()
    local run, h, _, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local r1 = LrOps.execute(run, baseJob('mask_geom_create', {
        mask_type = 'linear_gradient', name = '天空渐变',
        geometry = {ZeroX=0.5, ZeroY=0.45, FullX=0.5, FullY=0.05},
        params = {LocalExposure2012 = -0.5, LocalDehaze = 0.2},
    }), baseline, h)
    assert(r1.ok and #vc.MaskGroupBasedCorrections == 1)
    local cid = r1.mask.correction_id

    -- Attach boolean subtract luminance range onto existing gradient mask
    local r2 = LrOps.execute(run, baseJob('mask_geom_create', {
        mask_type = 'luminance_range', sub_op = 'subtract', target_correction_id = cid,
        geometry = {low=0.0, high=0.35, low_feather=0.0, high_feather=0.45},
    }), baseline, h)
    assert(r2.ok and #vc.MaskGroupBasedCorrections[1].CorrectionMasks == 2)
    assert(vc.MaskGroupBasedCorrections[1].CorrectionMasks[2].MaskBlendMode == 1)

    local r3 = LrOps.execute(run, baseJob('mask_delete', {correction_id = cid}), baseline, h)
    assert(r3.ok and r3.mask.remaining == 0 and #vc.MaskGroupBasedCorrections == 0)
end)

test('wb_preset, auto_tone, reset_develop, rotate_flip, upright_apply, panel_toggle, hdr_apply', function()
    local run, h, master, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}

    local rwb = LrOps.execute(run, baseJob('wb_preset', {WhiteBalance='Daylight'}), baseline, h)
    assert(rwb.ok and vc.WhiteBalance == 'Daylight')

    local rat = LrOps.execute(run, baseJob('auto_tone', nil), baseline, h)
    assert(rat.ok and vc.Exposure2012 == 0.42)

    local rrs = LrOps.execute(run, baseJob('reset_develop', nil), baseline, h)
    assert(rrs.ok and vc.Exposure2012 == 0)

    local rrot = LrOps.execute(run, baseJob('rotate_flip', {op='rotate_right'}), baseline, h)
    assert(rrot.ok and rrot.transform.orientation == 'BC' and vc.orientation == 'BC')

    local rup = LrOps.execute(run, baseJob('upright_apply', {PerspectiveUpright=1, CropConstrainToWarp=1}), baseline, h)
    assert(rup.ok and vc.PerspectiveUpright == 1)

    local rpan = LrOps.execute(run, baseJob('panel_toggle', {EnableToneCurve=false}), baseline, h)
    assert(rpan.ok and vc.EnableToneCurve == false)

    local rhdr = LrOps.execute(run, baseJob('hdr_apply', {HDREditMode=1, HDRMaxValue=2.5, SDRContrast=15}), baseline, h)
    assert(rhdr.ok and vc.HDREditMode == 1 and vc.HDRMaxValue == 2.5 and vc.SDRContrast == 15)
    assert(master.HDREditMode == 0 and master.orientation == 'AB')
end)

test('vc_list, vc_rename (refuses protected name), and sync_settings (leaves target master untouched)', function()
    local run, h, _, vc, syncedMaster, syncedVc = makeMockRun({startAsVc=true})
    vc.Exposure2012 = 0.75
    vc.HDREditMode = 1
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}

    local rlist = LrOps.execute(run, baseJob('vc_list', nil), nil, h)
    assert(rlist.ok and rlist.count == 2 and rlist.copies[2].is_virtual_copy == true)

    local rren = LrOps.execute(run, baseJob('vc_rename', {copy_name='日落暖调 v2'}), baseline, h)
    assert(rren.ok and rren.copy.copy_name == '日落暖调 v2')

    local okProt, errProt = pcall(LrOps.execute, run, baseJob('vc_rename', {copy_name='Final Master'}), baseline, h)
    assert(not okProt and errProt.code == 'protected_photo')

    local rsync = LrOps.execute(run, baseJob('sync_settings', {
        target_paths = {'/photos/DSC_0002.NEF'},
        modules = {'basic', 'hdr'},
        copy_prefix = 'Batch Sync 01',
    }), baseline, h)
    assert(rsync.ok and rsync.sync.total == 1 and rsync.sync.failed == 0)
    assert(syncedVc.Exposure2012 == 0.75 and syncedVc.HDREditMode == 1)
    assert(syncedMaster.Exposure2012 == 0)
end)

test('mask_geom_create/edit/delete pass plain Lua tables (no Json.array metatable) and UUID IDs', function()
    local run, h, _, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    local ref = run:selection()
    local origApply = ref.photo.applyDevelopSettings
    local function assertNoMetatable(v, path)
        if type(v) ~= 'table' then return end
        assert(getmetatable(v) == nil, 'unexpected metatable at ' .. path)
        for k, child in pairs(v) do
            assertNoMetatable(child, path .. '.' .. tostring(k))
        end
    end
    ref.photo.applyDevelopSettings = function(self, patch)
        assertNoMetatable(patch, 'patch')
        return origApply(self, patch)
    end

    local r1 = LrOps.execute(run, baseJob('mask_geom_create', {
        mask_type = 'luminance_range',
        name = 'Highlights',
        geometry = {low=0.5, high=0.95, low_feather=0.4, high_feather=1.0},
        params = {LocalExposure2012 = -0.3},
    }), baseline, h)
    assert(r1.ok)
    local entry = vc.MaskGroupBasedCorrections[1]
    assert(type(entry.CorrectionID) == 'string' and entry.CorrectionID:match('^%x+-%x+-4%x+-8%x+-%x+$'))
    assert(type(entry.CorrectionSyncID) == 'string' and #entry.CorrectionSyncID == 32)
    assert(type(entry.CorrectionMasks[1].MaskID) == 'string' and entry.CorrectionMasks[1].MaskID:match('^%x+-%x+-4%x+-8%x+-%x+$'))

    local r2 = LrOps.execute(run, baseJob('mask_geom_create', {
        mask_type = 'color_range',
        target_correction_id = r1.mask.correction_id,
        sub_op = 'intersect',
        geometry = {L=0.5, a=0.1, b=-0.2, refine=40},
    }), baseline, h)
    assert(r2.ok)

    local r3 = LrOps.execute(run, baseJob('mask_edit', {
        correction_id = r1.mask.correction_id,
        name = 'Highlights v2',
        params = {LocalExposure2012 = -0.2},
    }), baseline, h)
    assert(r3.ok)

    local r4 = LrOps.execute(run, baseJob('mask_delete', {
        correction_id = r1.mask.correction_id,
    }), baseline, h)
    assert(r4.ok and r4.mask.remaining == 0)
end)

test('rotate_flip uses native rotateLeft/rotateRight and returns sdk_unavailable for unsupported flip', function()
    local run, h, _, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    vc.orientation = nil
    local ref = run:selection()
    local dims = {width=6000, height=4000}
    local origRaw = ref.photo.getRawMetadata
    ref.photo.getRawMetadata = function(self, k)
        if k == 'croppedDimensions' then return {width=dims.width, height=dims.height} end
        return origRaw(self, k)
    end
    ref.photo.rotateRight = function()
        dims = {width=dims.height, height=dims.width}
    end
    ref.photo.rotateLeft = function()
        dims = {width=dims.height, height=dims.width}
    end
    local origApply = ref.photo.applyDevelopSettings
    ref.photo.applyDevelopSettings = function(self, patch)
        -- Simulate LR 16.0.1 ignoring orientation in applyDevelopSettings
        if patch.orientation ~= nil then return end
        return origApply(self, patch)
    end

    local rr = LrOps.execute(run, baseJob('rotate_flip', {op='rotate_right'}), baseline, h)
    assert(rr.ok and rr.transform.method == 'rotateRight')
    assert(dims.width == 4000 and dims.height == 6000)

    local rl = LrOps.execute(run, baseJob('rotate_flip', {op='rotate_left'}), baseline, h)
    assert(rl.ok and rl.transform.method == 'rotateLeft')
    assert(dims.width == 6000 and dims.height == 4000)

    local okFlip, errFlip = pcall(LrOps.execute, run, baseJob('rotate_flip', {op='flip_horizontal'}), baseline, h)
    assert(not okFlip and errFlip.code == 'sdk_unavailable')
end)

test('profile_apply falls back to Look when CameraProfile is an Enhanced Profile', function()
    local run, h, _, vc = makeMockRun({startAsVc=true})
    local baseline = {issuedAt=0, snapshot={path='/photos/DSC_0001.NEF'}}
    vc.CameraProfile = 'Adobe Standard'
    vc.Look = {Name = 'Adobe Color', Amount = 1}
    local ref = run:selection()
    ref.photo.applyDevelopSettings = function(_, patch)
        if patch.CameraProfile == 'Adobe Landscape' then
            -- Legacy DCP lookup misses on Enhanced Profile; LR leaves CameraProfile unchanged.
            return
        end
        if patch.CameraProfile ~= nil then vc.CameraProfile = patch.CameraProfile end
        if patch.Look ~= nil then vc.Look = {Name = patch.Look.Name, Amount = 1} end
    end

    local res = LrOps.execute(run, baseJob('profile_apply', {CameraProfile='Adobe Landscape'}), baseline, h)
    assert(res.ok and res.profile.Look.Name == 'Adobe Landscape' and vc.CameraProfile == 'Adobe Standard')
end)

test('SdkCapabilityProbe collects sorted read-only members and keyword hits', function()
    local Probe = require 'SdkCapabilityProbe'
    local fakeCtrl = {
        setAutoTone = function() end,
        removeDust = function() end,
        getValue = function() end,
    }
    local fakeApp = {
        versionString = function() return '16.0.1' end,
        versionTable = function() return {major=16, minor=0, revision=1, build=0} end,
    }
    local fakePhoto = {
        rotateLeft = function() end,
        rotateRight = function() end,
        getDevelopSettings = function() return {} end,
    }
    local report = Probe.collect(fakeCtrl, fakeApp, fakePhoto)
    assert(report.read_only == true)
    assert(report.lr_version_string == '16.0.1')
    assert(report.controller.candidate_probes.removeDust == 'function')
    assert(report.controller.candidate_probes.removeReflections == 'nil')
    assert(report.photo.candidate_probes.rotateLeft == 'function')
    assert(report.photo.candidate_probes.flipHorizontal == 'nil')
end)

print('LrOps: ' .. tostring(passed) .. ' tests passed')
