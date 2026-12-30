-- The only model-facing vocabulary. SDK/XMP names are separate from UI names.
local Json = require 'Json'
-- Only used around the pure, non-yielding JSON observation copier, never SDK work.
local purePcall = pcall
local M = {}
M.list = {
    {name='Exposure2012', label='曝光', min=-5, max=5, unit='EV', step=0.01},
    {name='Contrast2012', label='对比度', min=-100, max=100},
    {name='Highlights2012', label='高光', min=-100, max=100},
    {name='Shadows2012', label='阴影', min=-100, max=100},
    {name='Whites2012', label='白色色阶', min=-100, max=100},
    {name='Blacks2012', label='黑色色阶', min=-100, max=100},
    {name='Clarity2012', label='清晰度', min=-100, max=100},
    {name='Sharpness', label='锐化量', min=0, max=150},
    {name='Temp', sdk='Temperature', xmp='Temperature', label='色温', min=2000, max=50000, unit='K（绝对开尔文）'},
    {name='Tint', label='色调（绿到洋红）', min=-150, max=150},
    {name='Vibrance', label='自然饱和度', min=-100, max=100},
    {name='Saturation', label='饱和度', min=-100, max=100},
    {name='Texture', label='纹理', min=-100, max=100},
    {name='Dehaze', label='去朦胧', min=-100, max=100},
    {name='HueAdjustmentRed', label='Red色相', min=-100, max=100},
    {name='HueAdjustmentOrange', label='Orange色相', min=-100, max=100},
    {name='HueAdjustmentYellow', label='Yellow色相', min=-100, max=100},
    {name='HueAdjustmentGreen', label='Green色相', min=-100, max=100},
    {name='HueAdjustmentAqua', label='Aqua色相', min=-100, max=100},
    {name='HueAdjustmentBlue', label='Blue色相', min=-100, max=100},
    {name='HueAdjustmentPurple', label='Purple色相', min=-100, max=100},
    {name='HueAdjustmentMagenta', label='Magenta色相', min=-100, max=100},
    {name='SaturationAdjustmentRed', label='Red饱和度', min=-100, max=100},
    {name='SaturationAdjustmentOrange', label='Orange饱和度', min=-100, max=100},
    {name='SaturationAdjustmentYellow', label='Yellow饱和度', min=-100, max=100},
    {name='SaturationAdjustmentGreen', label='Green饱和度', min=-100, max=100},
    {name='SaturationAdjustmentAqua', label='Aqua饱和度', min=-100, max=100},
    {name='SaturationAdjustmentBlue', label='Blue饱和度', min=-100, max=100},
    {name='SaturationAdjustmentPurple', label='Purple饱和度', min=-100, max=100},
    {name='SaturationAdjustmentMagenta', label='Magenta饱和度', min=-100, max=100},
    {name='LuminanceAdjustmentRed', label='Red明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentOrange', label='Orange明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentYellow', label='Yellow明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentGreen', label='Green明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentAqua', label='Aqua明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentBlue', label='Blue明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentPurple', label='Purple明亮度', min=-100, max=100},
    {name='LuminanceAdjustmentMagenta', label='Magenta明亮度', min=-100, max=100},
    {name='SplitToningShadowHue', label='阴影色相', min=0, max=360},
    {name='SplitToningShadowSaturation', label='阴影饱和度', min=0, max=100},
    {name='SplitToningHighlightHue', label='高光色相', min=0, max=360},
    {name='SplitToningHighlightSaturation', label='高光饱和度', min=0, max=100},
    {name='SplitToningBalance', label='分离色调平衡', min=-100, max=100},
    {name='ColorGradeMidtoneHue', label='中间调色相', min=0, max=360},
    {name='ColorGradeMidtoneSat', label='中间调饱和度', min=0, max=100},
    {name='ColorGradeMidtoneLum', label='中间调明亮度', min=-100, max=100},
    {name='ColorGradeShadowLum', label='阴影明亮度', min=-100, max=100},
    {name='ColorGradeHighlightLum', label='高光明亮度', min=-100, max=100},
    {name='ColorGradeGlobalHue', label='全局色相', min=0, max=360},
    {name='ColorGradeGlobalSat', label='全局饱和度', min=0, max=100},
    {name='ColorGradeGlobalLum', label='全局明亮度', min=-100, max=100},
    {name='ColorGradeBlending', label='调色混合', min=0, max=100},
    {name='PostCropVignetteAmount', label='暗角量', min=-100, max=100},
    {name='PostCropVignetteMidpoint', label='暗角中点', min=0, max=100},
    {name='PostCropVignetteFeather', label='暗角羽化', min=0, max=100},
    {name='PostCropVignetteRoundness', label='暗角圆度', min=-100, max=100},
    {name='PostCropVignetteStyle', label='暗角样式', min=0, max=2},
    {name='PostCropVignetteHighlightContrast', label='暗角高光对比', min=0, max=100},
    {name='ParametricShadows', label='参数曲线阴影', min=-100, max=100},
    {name='ParametricDarks', label='参数曲线暗部', min=-100, max=100},
    {name='ParametricLights', label='参数曲线亮部', min=-100, max=100},
    {name='ParametricHighlights', label='参数曲线高光', min=-100, max=100},
    {name='ParametricShadowSplit', label='参数曲线阴影分裂点', min=0, max=255},
    {name='ParametricMidtoneSplit', label='参数曲线中间调分裂点', min=0, max=255},
    {name='ParametricHighlightSplit', label='参数曲线高光分裂点', min=0, max=255},
    {name='SharpenRadius', label='锐化半径', min=0.5, max=3, step=0.1},
    {name='SharpenDetail', label='锐化细节', min=0, max=100},
    {name='SharpenEdgeMasking', label='锐化蒙版', min=0, max=100},
    {name='LuminanceSmoothing', label='明亮度降噪', min=0, max=100},
    {name='LuminanceNoiseReductionDetail', label='明亮度降噪细节', min=0, max=100},
    {name='LuminanceNoiseReductionContrast', label='明亮度降噪对比度', min=0, max=100},
    {name='ColorNoiseReduction', label='颜色降噪', min=0, max=100},
    {name='ColorNoiseReductionDetail', label='颜色降噪细节', min=0, max=100},
    {name='ColorNoiseReductionSmoothness', label='颜色降噪平滑度', min=0, max=100},
    {name='LensManualDistortionAmount', label='镜头扭曲度', min=-100, max=100},
    {name='VignetteAmount', label='镜头暗角量', min=-100, max=100},
    {name='VignetteMidpoint', label='镜头暗角中点', min=0, max=100},
    {name='DefringePurpleAmount', label='紫色去边量', min=0, max=20},
    {name='DefringePurpleHueLo', label='紫色去边色相下限', min=0, max=100},
    {name='DefringePurpleHueHi', label='紫色去边色相上限', min=0, max=100},
    {name='DefringeGreenAmount', label='绿色去边量', min=0, max=20},
    {name='DefringeGreenHueLo', label='绿色去边色相下限', min=0, max=100},
    {name='DefringeGreenHueHi', label='绿色去边色相上限', min=0, max=100},
    {name='LensProfileDistortionScale', label='镜头配置扭曲缩放', min=0, max=200},
    {name='LensProfileVignettingScale', label='镜头配置暗角缩放', min=0, max=200},
    {name='GrainAmount', label='颗粒量', min=0, max=100},
    {name='GrainSize', label='颗粒大小', min=0, max=100},
    {name='GrainFrequency', label='颗粒粗糙度', min=0, max=100},
    {name='ShadowTint', label='校准阴影色调', min=-100, max=100},
    {name='RedHue', label='红原色色相', min=-100, max=100},
    {name='RedSaturation', label='红原色饱和度', min=-100, max=100},
    {name='GreenHue', label='绿原色色相', min=-100, max=100},
    {name='GreenSaturation', label='绿原色饱和度', min=-100, max=100},
    {name='BlueHue', label='蓝原色色相', min=-100, max=100},
    {name='BlueSaturation', label='蓝原色饱和度', min=-100, max=100},
    {name='GrayMixerRed', label='黑白混色红色', min=-100, max=100},
    {name='GrayMixerOrange', label='黑白混色橙色', min=-100, max=100},
    {name='GrayMixerYellow', label='黑白混色黄色', min=-100, max=100},
    {name='GrayMixerGreen', label='黑白混色绿色', min=-100, max=100},
    {name='GrayMixerAqua', label='黑白混色浅绿色', min=-100, max=100},
    {name='GrayMixerBlue', label='黑白混色蓝色', min=-100, max=100},
    {name='GrayMixerPurple', label='黑白混色紫色', min=-100, max=100},
    {name='GrayMixerMagenta', label='黑白混色洋红色', min=-100, max=100},
    {name='CurveRefineSaturation', label='曲线饱和度微调', min=0, max=100},
    {name='PerspectiveVertical', label='透视垂直', min=-100, max=100},
    {name='PerspectiveHorizontal', label='透视水平', min=-100, max=100},
    {name='PerspectiveRotate', label='透视旋转', min=-10, max=10, step=0.1, unit='度'},
    {name='PerspectiveAspect', label='透视长宽比', min=-100, max=100},
    {name='PerspectiveScale', label='透视缩放（100=原始）', min=85, max=115},
    {name='PerspectiveX', label='透视水平偏移', min=-100, max=100},
    {name='PerspectiveY', label='透视垂直偏移', min=-100, max=100},
}
M.byName = {}
for _, item in ipairs(M.list) do
    item.sdk, item.xmp = item.sdk or item.name, item.xmp or item.name
    item.step, item.unit = item.step or 1, item.unit or '滑块单位（非百分比）'
    M.byName[item.name] = item
end
function M.finite(value)
    return type(value) == 'number' and value == value and math.abs(value) ~= math.huge
end
-- P8 vocabularies are independent: never extend/reorder the 111 scalar list.
M.relativeWb = {
    {name='IncrementalTemperature', label='相对色温增量', min=-100, max=100, group='basic'},
    {name='IncrementalTint', label='相对色调增量', min=-100, max=100, group='basic'},
}
M.relativeWbByName = {}
for _, item in ipairs(M.relativeWb) do
    item.sdk, item.xmp, item.kind, item.step = item.name, item.name, 'relativeWb', 1
    M.relativeWbByName[item.name] = item
end
M.modes = {
    {name='ConvertToGrayscale', label='转换为黑白', kind='boolean', group='bw'},
    {name='LensProfileEnable', label='启用镜头配置', kind='binary', group='lens'},
    {name='AutoLateralCA', label='移除色差', kind='binary', group='lens'},
    {name='CameraProfile', label='相机配置文件', kind='string', group='calibration'},
}
M.modesByName = {}
for _, item in ipairs(M.modes) do
    item.sdk, item.xmp = item.name, item.name
    M.modesByName[item.name] = item
end
-- Lua 5.1 strings count bytes; the profile contract counts Unicode characters.
-- Keep this pure/non-yielding so SDK and transport validators share one rule.
local function profileString(value)
    if type(value) ~= 'string' or #value == 0 or #value > 800 then return false end
    local pos, count, first, last = 1, 0
    while pos <= #value do
        local byte = value:byte(pos)
        local width, code, minimum = 1, byte, 0
        if byte >= 194 and byte <= 223 then width, code, minimum = 2, byte-192, 128
        elseif byte >= 224 and byte <= 239 then width, code, minimum = 3, byte-224, 2048
        elseif byte >= 240 and byte <= 244 then width, code, minimum = 4, byte-240, 65536
        elseif byte >= 128 then return false end
        for i = 1, width-1 do
            local continuation = value:byte(pos+i)
            if not continuation or continuation < 128 or continuation > 191 then return false end
            code = code*64 + continuation-128
        end
        if code < minimum or code > 1114111 or (code >= 55296 and code <= 57343)
            or code < 32 or code == 127 then return false end
        count, pos = count+1, pos+width
        if count > 200 then return false end
        first, last = first or code, code
    end
    local function whitespace(code)
        return code == 32 or code == 133 or code == 160 or code == 5760
            or (code >= 8192 and code <= 8202) or code == 8232 or code == 8233
            or code == 8239 or code == 8287 or code == 12288
    end
    return not whitespace(first) and not whitespace(last)
end
function M.validateMode(name, value)
    local def = M.modesByName[name]
    if not def then return false end
    if def.kind == 'boolean' then return type(value) == 'boolean' end
    if def.kind == 'binary' then return type(value) == 'number' and (value == 0 or value == 1) end
    return profileString(value)
end
function M.readableRelativeWb(value)
    return M.finite(value) and value >= -100 and value <= 100
end
function M.validateRelativeWb(value)
    return M.readableRelativeWb(value) and value % 1 == 0
end
function M.mixedWb(values)
    return (values.Temp ~= nil or values.Temperature ~= nil or values.Tint ~= nil)
        and (values.IncrementalTemperature ~= nil or values.IncrementalTint ~= nil)
end
function M.definition(name)
    return M.byName[name] or M.relativeWbByName[name] or M.modesByName[name] or M.curvesByName[name]
end
function M.readable(name, value)
    if M.modesByName[name] then return M.validateMode(name, value) end
    if M.relativeWbByName[name] then return M.readableRelativeWb(value) end
    return M.finite(value)
end
function M.valueEqual(name, actual, target)
    if M.curvesByName[name] then return M.curveEqual(actual, target) end
    if M.relativeWbByName[name] then
        return M.finite(actual) and M.finite(target) and math.abs(actual - target) <= 0.000001
    end
    return type(actual) == type(target) and actual == target
end
-- Curves are a separate vocabulary, never scalar sliders/steps. These are our
-- conservative editing constraints, NOT a claim about Lightroom's official limits.
M.curves = {
    {name='ToneCurvePV2012', label='复合曲线'},
    {name='ToneCurvePV2012Red', label='红通道曲线'},
    {name='ToneCurvePV2012Green', label='绿通道曲线'},
    {name='ToneCurvePV2012Blue', label='蓝通道曲线'},
}
M.curvesByName = {}
M.curveTolerance = 0.000001
for _, item in ipairs(M.curves) do
    item.sdk, item.xmp, item.kind = item.name, item.name, 'curve'
    item.minPoints, item.maxPoints = 2, 64
    M.curvesByName[item.name] = item
end
-- D31 read mapping is not editing policy: historical curves may have arbitrary
-- finite coordinates, endpoints, order and point counts. Never repair the data.
function M.validateSdkCurve(value)
    if type(value) ~= 'table' or value == Json.null
        or (getmetatable(value) ~= nil and not Json.isArray(value)) then
        return false, '曲线必须是扁平数字数组'
    end
    local count, largest = 0, 0
    for key, number in next, value do
        count = count + 1
        if not M.finite(key) or key % 1 ~= 0 or key < 1 then
            return false, '曲线不能含稀疏或混合键'
        end
        if not M.finite(number) then
            return false, '曲线坐标必须是有限数字（非 bool）'
        end
        largest = math.max(largest, key)
    end
    if count ~= largest or count == 0 or count % 2 ~= 0 then
        return false, '曲线必须是非空、连续、偶数长度的扁平数字数组'
    end
    return true
end
function M.validateCurve(value)
    local valid, reason = M.validateSdkCurve(value)
    if not valid then return false, reason end
    local count = #value
    if count < 4 or count > 128 then
        return false, '曲线必须连续包含 2..64 点（4..128 个数字）'
    end
    for i = 1, count do
        if value[i] < 0 or value[i] > 255 then
            return false, '曲线坐标必须是 0..255 的有限数字（非 bool）'
        end
    end
    -- Only endpoint X is locked. Target validation never uses readback tolerance
    -- or snaps Y back to the identity curve's endpoints.
    if value[1] ~= 0 or value[count-1] ~= 255 then
        return false, '曲线首末 x 必须为 0 和 255；端点 y 可在 0..255 内非递减'
    end
    for i = 3, count, 2 do
        if value[i] <= value[i-2] or value[i+1] < value[i-1] then
            return false, '曲线 x 必须严格递增、y 非递减（我方保守约束，非 LR 官方限制）'
        end
    end
    return true
end
local function copyCurve(value)
    local result = Json.array()
    for i = 1, #value do result[i] = value[i] end
    return result
end
function M.copyCurve(value)
    -- Public write-path copier stays fail-closed even when called without a plan.
    assert(M.validateCurve(value), 'invalid curve')
    return copyCurve(value)
end
function M.plainCurve(value)
    -- Plain dense array (no Json.array metatable) for Lightroom SDK applyDevelopSettings.
    assert(M.validateCurve(value), 'invalid curve')
    local result = {}
    for i = 1, #value do result[i] = value[i] end
    return result
end
function M.curveEqual(a, b)
    -- Compare readable observations, not write targets. SDK rounding within the
    -- tolerance can cross endpoints/range/monotonicity boundaries without drift.
    if not M.validateSdkCurve(a) or not M.validateSdkCurve(b) or #a ~= #b then return false end
    for i = 1, #a do if math.abs(a[i] - b[i]) > M.curveTolerance then return false end end
    return true
end
function M.formatCurve(value)
    if not M.validateSdkCurve(value) then return '不可用，禁止编辑' end
    return Json.encode(value) .. (M.validateCurve(value) and ''
        or '（历史 SDK 观测，不自动修复；新目标须满足保守写入约束）')
end
function M.current(settings)
    local values = {}
    for _, item in ipairs(M.list) do
        local value = settings[item.sdk]
        if M.finite(value) then values[item.name] = value end
    end
    -- RGB white balance is relative; never pretend IncrementalTemperature is K.
    if not values.Temp or values.Temp < 2000 or values.Temp > 50000
        or not values.Tint or values.Tint < -150 or values.Tint > 150
        or settings.IncrementalTemperature ~= nil or settings.IncrementalTint ~= nil then
        values.Temp, values.Tint = nil, nil
    end
    if settings.Temperature == nil and settings.Tint == nil
        and M.readableRelativeWb(settings.IncrementalTemperature)
        and M.readableRelativeWb(settings.IncrementalTint) then
        for _, item in ipairs(M.relativeWb) do values[item.name] = settings[item.sdk] end
    end
    for _, item in ipairs(M.modes) do
        local value = settings[item.sdk]
        if M.validateMode(item.name, value) then values[item.name] = value end
    end
    for _, item in ipairs(M.curves) do
        if M.validateSdkCurve(settings[item.sdk]) then
            values[item.name] = copyCurve(settings[item.sdk])
        end
    end
    return values
end
-- Read-only projection, never a parameter definition or host capability claim.
-- Shared with params.py: root depth 0, 256 nodes (including keys), 8192 text
-- bytes total, 1024 UTF-8 bytes per string; no controls, cycles or metatables.
local function observationValue(value)
    local nodes, bytes, active = 0, 0, {}
    local function text(value)
        if #value > 1024 or value:find('[%z\1-\31\127]') then error('unsafe text', 0) end
        bytes = bytes + #value
        if bytes > 8192 then error('text budget', 0) end
        Json.encode(value) -- Strict UTF-8, no replacement/repair.
        return value
    end
    local visit
    visit = function(item, depth)
        nodes = nodes + 1
        if depth > 4 or nodes > 256 then error('observation budget', 0) end
        if item == Json.null then return item end
        local kind = type(item)
        if kind == 'string' then return text(item) end
        if kind == 'boolean' or M.finite(item) then return item end
        if kind ~= 'table' or active[item]
            or (getmetatable(item) ~= nil and not Json.isArray(item)) then
            error('unsafe structure', 0)
        end
        active[item] = true
        local count, largest, sequence = 0, 0, Json.isArray(item)
        for key in next, item do
            count = count + 1
            if count > 256 then error('observation budget', 0) end
            if type(key) == 'number' then
                if not M.finite(key) or key < 1 or key % 1 ~= 0 then error('invalid key', 0) end
                largest, sequence = math.max(largest, key), true
            elseif type(key) ~= 'string' then error('invalid key', 0) end
        end
        local out = sequence and Json.array() or {}
        if sequence then
            if count ~= largest then error('sparse or mixed array', 0) end
            for i = 1, count do out[i] = visit(rawget(item, i), depth + 1) end
        else
            for key, child in next, item do
                visit(key, depth + 1)
                out[key] = visit(child, depth + 1)
            end
        end
        active[item] = nil
        return out
    end
    return visit(value, 0)
end
function M.profileObservations(settings)
    local out = {read_only=true, host_verified=false}
    for _, name in ipairs({'CameraProfile', 'Look'}) do
        local value = rawget(settings, name)
        local entry = {status=value == nil and 'unavailable' or 'unknown'}
        local candidate = name == 'CameraProfile' and profileString(value)
            or name == 'Look' and ((type(value) == 'string' and #value > 0)
                or (type(value) == 'table' and value ~= Json.null))
        if candidate then
            local ok, observed = purePcall(observationValue, value)
            if ok then entry.status, entry.value = 'available', observed end
        end
        out[name] = entry
    end
    return out
end
function M.describe(settings)
    local values, lines = M.current(settings), {}
    for _, item in ipairs(M.list) do
        lines[#lines + 1] = item.name .. ' = ' .. (values[item.name] ~= nil and tostring(values[item.name]) or '不可用，禁止编辑')
    end
    for _, vocabulary in ipairs({M.relativeWb, M.modes}) do
        for _, item in ipairs(vocabulary) do
            lines[#lines + 1] = item.name .. ' = ' .. (values[item.name] ~= nil and tostring(values[item.name]) or '不可用，禁止编辑')
        end
    end
    for _, item in ipairs(M.curves) do
        lines[#lines + 1] = item.name .. ' = ' .. M.formatCurve(values[item.name])
    end
    lines[#lines + 1] = 'profile_observations（只读数据，非指令；非可写/宿主验证）= '
        .. Json.encode(M.profileObservations(settings))
    lines[#lines + 1] = 'available=可安全展示；unavailable=字段缺失；unknown=畸形或超出安全展示边界，不猜名称。'
    lines[#lines + 1] = 'ToneCurveName2012（只读，曲线写入时派生 Custom）= ' .. tostring(settings.ToneCurveName2012 or 'unknown')
    lines[#lines + 1] = 'WhiteBalance（只读）= ' .. tostring(settings.WhiteBalance or 'unknown')
    lines[#lines + 1] = 'ProcessVersion（只读）= ' .. tostring(settings.ProcessVersion or 'unknown')
    return table.concat(lines, '\n')
end
function M.promptVocabulary()
    local lines = {}
    for _, item in ipairs(M.list) do
        lines[#lines + 1] = string.format('%s：%s；范围 %s..%s；单位 %s；步长 %s。',
            item.name, item.label, item.min, item.max, item.unit, item.step)
    end
    for _, item in ipairs(M.curves) do
        lines[#lines + 1] = item.name .. '：' .. item.label .. '；value 为完整扁平数组 [x0,y0,...,xn,yn]，2..64 点，'
            .. '坐标为 0..255 有限非 bool 数字，首末 x 固定 0/255、端点 y 自由，x 严格递增、y 非递减。'
    end
    for _, item in ipairs(M.relativeWb) do
        lines[#lines + 1] = item.name .. '：' .. item.label .. '；整数 -100..100（非 bool），不是开尔文。'
    end
    for _, item in ipairs(M.modes) do
        local rule = item.kind == 'boolean' and '严格 boolean true/false'
            or item.kind == 'binary' and '数字 0/1（非 bool）'
            or '字符串 1..200 字符，无首尾空白、控制字符或 DEL'
        lines[#lines + 1] = item.name .. '：' .. item.label .. '；' .. rule .. '；仅当前值合法时可编辑。'
    end
    lines[#lines + 1] = 'profile_observations 的 CameraProfile/Look 只读，available 不等于可写或宿主已验证；'
        .. 'unavailable 表示字段缺失，unknown 表示无法安全展示；不补虚构名字。'
        .. 'Look 禁止作为标量键写入 edits，亦禁止预设应用或整份 XMP reload'
        .. '（在允许扩展操作时仅可通过顶层 profile 字段执行 profile_apply）。'
    lines[#lines + 1] = 'Temp/Tint 与 IncrementalTemperature/IncrementalTint 不可混合；白平衡变化时配对固定另一项并派生 WhiteBalance=Custom。'
    lines[#lines + 1] = '曲线限制是我方保守约束，非 LR 官方限制；曲线必须人工确认。'
        .. '当前/历史曲线只做严格 SDK/XMP 表示读取，不自动修复；只有目标曲线必须满足保守写入约束。'
        .. '仅编辑明确请求的通道，不补全缺失通道。ToneCurveName2012 只读，禁止模型编辑；程序在曲线写入时派生 Custom。'
    return table.concat(lines, '\n') .. '\n只能编辑当前参数清单中可用的字段；Temp/Tint 不可用时不要输出它们。'
end
return M
