local Params = require 'Params'
local Json = require 'Json'
local M = {}
local function object(value)
    return type(value) == 'table' and value ~= Json.null and not Json.isArray(value)
end
function M.validate(plan, current, original)
    if not object(plan) or type(plan.analysis) ~= 'string' or not plan.analysis:find('%S')
        or #plan.analysis > 4000 or not Json.isArray(plan.edits) or #plan.edits > 64
        or (plan.confidence ~= 'high' and plan.confidence ~= 'medium' and plan.confidence ~= 'low') then
        error('调整方案结构不正确或过长，未执行。', 0)
    end
    for key in pairs(plan) do
        if key ~= 'analysis' and key ~= 'confidence' and key ~= 'edits' then error('方案包含未知字段，未执行。', 0) end
    end
    local size = 0
    for key in next, plan.edits do
        size = size + 1
        if type(key) ~= 'number' or key % 1 ~= 0 or key < 1 or key > #plan.edits then
            error('编辑列表必须为连续数组，未执行。', 0)
        end
    end
    if size ~= #plan.edits then error('编辑列表必须为连续数组，未执行。', 0) end
    local counts, accepted, warnings = {}, {}, {}
    for _, edit in ipairs(plan.edits) do
        if object(edit) and type(edit.param) == 'string' then counts[edit.param] = (counts[edit.param] or 0) + 1 end
    end
    if Params.mixedWb(counts) then error('不能混合绝对与相对白平衡，未执行。', 0) end
    for i, edit in ipairs(plan.edits) do
        local def = object(edit) and type(edit.param) == 'string' and Params.definition(edit.param)
        local reason
        if not def then reason = '参数不在白名单内'
        elseif counts[edit.param] > 1 then reason = '参数重复，所有同名项均丢弃'
        elseif def.kind == 'curve' then
            local valid, message = Params.validateCurve(edit.value)
            if not valid then reason = message
            elseif not Params.validateSdkCurve(current[edit.param]) then reason = '当前照片无法安全读取此曲线'
            end
        elseif Params.modesByName[edit.param] then
            if not Params.validateMode(edit.param, edit.value) then reason = '模式 value 类型或取值不合法'
            elseif not Params.validateMode(edit.param, current[edit.param]) then reason = '当前照片无法安全读取此参数'
            end
        elseif Params.relativeWbByName[edit.param] then
            if not Params.validateRelativeWb(edit.value) then reason = 'value 必须是 -100..100 的整数（非 bool）'
            elseif current.Temp ~= nil or current.Temperature ~= nil or current.Tint ~= nil
                or not Params.readableRelativeWb(current.IncrementalTemperature)
                or not Params.readableRelativeWb(current.IncrementalTint) then
                reason = '当前照片无法安全读取相对白平衡'
            end
        elseif not Params.finite(edit.value) then reason = 'value 必须是有限数字'
        elseif edit.value < def.min or edit.value > def.max then reason = '超出范围 ' .. def.min .. '..' .. def.max
        elseif edit.param == 'PostCropVignetteStyle' and edit.value ~= math.floor(edit.value) then
            reason = 'value 必须是整数'
        elseif math.abs(edit.value / def.step - math.floor(edit.value / def.step + 0.5)) > 0.000001 then
            reason = '不符合步长 ' .. def.step
        elseif not Params.finite(current[edit.param]) then reason = '当前照片无法安全读取此参数'
        end
        if object(edit) then
            for key in pairs(edit) do
                if key ~= 'param' and key ~= 'value' then reason = '编辑项含未知字段' end
            end
        end
        if reason then
            warnings[#warnings + 1] = '丢弃第 ' .. i .. ' 项' .. (def and '（' .. def.name .. '）' or '') .. '：' .. reason
        elseif def.kind == 'curve' then
            local raw = original or current
            if not Params.curveEqual(edit.value, current[edit.param])
                or raw.ToneCurveName2012 ~= 'Custom'
                or raw.EnableToneCurve == false then
                accepted[#accepted + 1] = {param=edit.param, value=Params.copyCurve(edit.value)}
            end
        elseif not Params.valueEqual(edit.param, edit.value, current[edit.param]) then
            accepted[#accepted + 1] = {param=edit.param, value=edit.value}
        end
    end
    return accepted, warnings
end

function M.hasCurves(edits)
    for _, edit in ipairs(edits) do if Params.curvesByName[edit.param] then return true end end
    return false
end
function M.toSettings(edits, original)
    local settings, fields, wbNames, requested = {}, {}, nil, {}
    for _, edit in ipairs(edits) do requested[edit.param] = true end
    if Params.mixedWb(requested) then error('不能混合绝对与相对白平衡，未执行。', 0) end
    for _, edit in ipairs(edits) do
        local def = assert(Params.definition(edit.param), 'unvalidated parameter')
        local curve, xmpValue = def.kind == 'curve', edit.value
        if Params.modesByName[edit.param] then
            assert(Params.validateMode(edit.param, edit.value), 'invalid mode')
            assert(Params.validateMode(edit.param, original[def.sdk]), 'unavailable mode')
            if def.kind == 'boolean' then xmpValue = edit.value and 'True' or 'False'
            elseif def.kind == 'binary' then xmpValue = edit.value == 1 and '1' or '0' end
        elseif Params.relativeWbByName[edit.param] then
            assert(Params.validateRelativeWb(edit.value), 'invalid relative white balance')
        end
        settings[def.sdk] = curve and Params.plainCurve(edit.value) or edit.value
        fields[#fields + 1] = {param=def.xmp, value=curve and Params.copyCurve(edit.value) or xmpValue}
        if edit.param == 'Temp' or edit.param == 'Tint' then wbNames = {'Temp', 'Tint'}
        elseif Params.relativeWbByName[edit.param] then wbNames = {'IncrementalTemperature', 'IncrementalTint'} end
    end
    if wbNames then
        local current = Params.current(original)
        if current[wbNames[1]] == nil or current[wbNames[2]] == nil then
            error('当前照片没有可读取的配对白平衡，未执行。', 0)
        end
        -- Lock the companion value too: switching As Shot/Auto to Custom must not
        -- accidentally recalculate it. These are explicit supporting XMP edits.
        for _, name in ipairs(wbNames) do
            local def = Params.definition(name)
            if settings[def.sdk] == nil then
                settings[def.sdk] = current[name]
                fields[#fields + 1] = {param=def.xmp, value=current[name]}
            end
        end
        settings.WhiteBalance = 'Custom'
        fields[#fields + 1] = {param='WhiteBalance', value='Custom'}
    end
    if M.hasCurves(edits) then
        settings.ToneCurveName2012 = 'Custom'
        fields[#fields + 1] = {param='ToneCurveName2012', value='Custom'}
        if type(original) == 'table' and original.EnableToneCurve == false then
            settings.EnableToneCurve = true
        end
    end
    return settings, fields
end
function M.describe(edits)
    local lines = {}
    for _, edit in ipairs(edits) do
        lines[#lines + 1] = edit.param .. ' → ' .. (Params.curvesByName[edit.param]
            and Params.formatCurve(edit.value) or tostring(edit.value))
    end
    if M.hasCurves(edits) then lines[#lines + 1] = 'ToneCurveName2012 → Custom（程序派生）' end
    return table.concat(lines, '\n')
end
return M
