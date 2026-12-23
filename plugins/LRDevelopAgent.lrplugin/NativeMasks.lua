-- D6 native mask logic. No imports, SDK calls, UI automation or XMP at require time.
-- SDK execution is supplied by BridgeCommands' caller-owned, yield-safe Run.
local Json = require 'Json'
local Params = require 'Params'
local M = {}
local GROUPS = 'MaskGroupBasedCorrections'
-- Our conservative evidence/resource limits, NOT Lightroom semantic ranges.
local COMPONENT_LIMIT, COMPONENT_TOTAL, COMPONENT_BYTES = 32, 256, 32768
-- Evidence integrity only: doubles lose integer/float lexemes at JSON decode.
-- Exclude 2^53 too: 2^53 + 1 rounds to it. Native Local params stay finite-only.
local EVIDENCE_NUMBER_MAX = 9007199254740991
local componentText = {
    What={'what', 128}, MaskID={'mask_id', 256}, MaskDigest={'mask_digest', 256},
    WholeImageArea={'whole_image_area', 256}, MaskSubType={'mask_subtype', 128},
}
local purePcall = pcall -- Only bounded JSON string validation below; never SDK/yield.
local localKeys = {
    'LocalExposure2012', 'LocalContrast2012', 'LocalHighlights2012', 'LocalShadows2012',
    'LocalWhites2012', 'LocalBlacks2012', 'LocalClarity2012', 'LocalDehaze', 'LocalTexture',
    'LocalSaturation', 'LocalTemperature', 'LocalTint', 'LocalSharpness',
    'LocalLuminanceNoise', 'LocalMoire', 'LocalDefringe',
}
local allowed = {}
for _, key in ipairs(localKeys) do allowed[key] = true end
local types = {
    subject={'aiSelection', 'subject'}, sky={'aiSelection', 'sky'},
    background={'aiSelection', 'background'}, objects={'aiSelection', 'objects'},
    people={'aiSelection', 'people'}, landscape={'aiSelection', 'landscape'},
    radial={'radialGradient'}, linear={'gradient'}, brush={'brush'},
    color={'rangeMask', 'color'}, luminance={'rangeMask', 'luminance'}, depth={'rangeMask', 'depth'},
}
local function object(v)
    return type(v) == 'table' and v ~= Json.null and not Json.isArray(v)
end
local function text(v, max)
    return type(v) == 'string' and #v > 0 and #v <= max and v:find('%S') ~= nil
        and not v:find('%c') and not v:find('\194[\128-\159]')
end
local function only(value, keys)
    for key in pairs(value) do if not keys[key] then return false end end
    return true
end
function M.isAction(action)
    return action == 'mask_snapshot' or action == 'mask_create' or action == 'mask_update'
end
function M.validateParams(values)
    if not object(values) or next(values) == nil then return false end
    for key, value in pairs(values) do
        -- Native storage units: no UI scaling, guessed ranges or boolean coercion.
        if not allowed[key] or not Params.finite(value) then return false end
    end
    return true
end
function M.validateJob(job, deferParams)
    if not object(job) or not M.isAction(job.action) then return false, 'invalid_job' end
    local keys = {protocol=true, instance_id=true, server_epoch=true, request_id=true, action=true, path=true}
    if not text(job.path, 4096) or not text(job.request_id, 256) then return false, 'invalid_job' end
    if job.action ~= 'mask_snapshot' then
        keys.expected_token, keys.params, keys.mask = true, true, true
        if not text(job.expected_token, 1024) or not object(job.mask) then return false, 'invalid_job' end
        local mask = job.mask
        if mask.name ~= nil and not text(mask.name, 128) then return false, 'invalid_job' end
        if job.action == 'mask_create' then
            if not only(mask, {type=true, name=true}) or type(mask.type) ~= 'string'
                or not types[mask.type] then return false, 'invalid_job' end
        elseif not only(mask, {correction_id=true, name=true}) or not text(mask.correction_id, 4096) then
            return false, 'invalid_job'
        end
        if not deferParams and not M.validateParams(job.params) then return false, 'invalid_params' end
    end
    if not only(job, keys) then return false, 'invalid_job' end
    return true
end
local function clone(v, seen)
    if type(v) ~= 'table' or v == Json.null then return v end
    seen = seen or {}
    if seen[v] then return seen[v] end
    local out = Json.isArray(v) and Json.array() or {}; seen[v] = out
    for k, item in pairs(v) do out[k] = clone(item, seen) end
    return out
end
local function sequence(v)
    if type(v) ~= 'table' or v == Json.null then return false end
    local count = 0
    for k in pairs(v) do
        if type(k) ~= 'number' or k < 1 or k % 1 ~= 0 then return false end
        count = count + 1
    end
    for i = 1, count do if v[i] == nil then return false end end
    return true
end
local function nonempty(v)
    return (type(v) == 'string' and v:find('%S') ~= nil)
        or (type(v) == 'table' and v ~= Json.null and next(v) ~= nil)
end
function M.geometryReady(group)
    local components = object(group) and group.CorrectionMasks
    if not sequence(components) or #components == 0 then return false end
    for _, mask in ipairs(components) do
        if not object(mask) or mask.What ~= 'Mask/Image'
            or type(mask.MaskID) ~= 'string' or not nonempty(mask.MaskID)
            or type(mask.MaskDigest) ~= 'string' or not nonempty(mask.MaskDigest)
            or not nonempty(mask.WholeImageArea) or mask.MaskActive == false
            or (mask.ErrorReason ~= nil and mask.ErrorReason ~= 0) then return false end
    end
    return true
end
local function index(settings, strict, fail)
    local groups = settings[GROUPS]
    if groups == nil then return {}, {} end
    if not sequence(groups) then
        if strict then fail('mask_ambiguous') end
        return {}, {}
    end
    local found, counts = {}, {}
    for i, group in ipairs(groups) do
        local id = object(group) and group.CorrectionSyncID
        if type(id) == 'string' and id:find('%S') then
            counts[id] = (counts[id] or 0) + 1
            found[id] = i
        elseif strict then fail('mask_ambiguous') end
    end
    for id, count in pairs(counts) do
        if count ~= 1 then
            if strict then fail('mask_ambiguous') end
            found[id] = nil
        end
    end
    return found, groups
end
local function evidenceNumber(value)
    return Params.finite(value) and math.abs(value) <= EVIDENCE_NUMBER_MAX
end
local function evidenceCost(value)
    local kind = type(value)
    if kind == 'string' then return 2 + 2 * #value end
    if kind == 'boolean' then return 5 end
    -- Retain the existing reservation despite the narrower evidence numeric domain.
    if kind == 'number' then return 312 end
    local cost = 2
    if Json.isArray(value) then
        for _, item in ipairs(value) do cost = cost + 1 + evidenceCost(item) end
    else
        for key, item in pairs(value) do cost = cost + 2 + evidenceCost(key) + evidenceCost(item) end
    end
    return cost
end
local function components(group, budget)
    local raw = group.CorrectionMasks
    if raw == nil then return Json.array(), 'absent' end
    if not sequence(raw) then return Json.array(), 'invalid' end
    if #raw > COMPONENT_LIMIT or #raw > budget.count then return Json.array(), 'limited' end
    local out = Json.array()
    for _, component in ipairs(raw) do
        if not object(component) then return Json.array(), 'invalid' end
        -- SDK arrays need not carry Json.array's marker; numeric keys serialize
        -- as an array, not the object Python requires. Do not project them as {}.
        for key in pairs(component) do
            if type(key) ~= 'string' then return Json.array(), 'invalid' end
        end
        local item = {}
        for source, spec in pairs(componentText) do
            local value = component[source]
            if value ~= nil then
                if source == 'WholeImageArea' and sequence(value) then
                    if #value < 1 or #value > 16 then return Json.array(), 'invalid' end
                    local area = Json.array()
                    for _, number in ipairs(value) do
                        if not evidenceNumber(number) then return Json.array(), 'invalid' end
                        area[#area + 1] = number
                    end
                    item[spec[1]] = area
                elseif source == 'MaskSubType' and evidenceNumber(value) then
                    item[spec[1]] = value
                elseif text(value, spec[2]) and purePcall(Json.encode, value) then
                    item[spec[1]] = value
                else return Json.array(), 'invalid' end
            end
        end
        if component.MaskActive ~= nil then
            if type(component.MaskActive) ~= 'boolean' then return Json.array(), 'invalid' end
            item.active = component.MaskActive
        end
        if component.ErrorReason ~= nil then
            if not evidenceNumber(component.ErrorReason) then return Json.array(), 'invalid' end
            item.error_reason = component.ErrorReason
        end
        out[#out + 1] = item
    end
    local cost = evidenceCost(out)
    if cost > budget.bytes then return Json.array(), 'limited' end
    budget.count, budget.bytes = budget.count - #out, budget.bytes - cost
    return out, 'ok'
end
function M.summary(settings)
    local out = Json.array()
    if not object(settings) then return out end
    local found, groups = index(settings)
    local ids = {}
    for id in pairs(found) do ids[#ids + 1] = id end
    table.sort(ids)
    local budget = {count=COMPONENT_TOTAL, bytes=COMPONENT_BYTES}
    for _, id in ipairs(ids) do
        local group, params = groups[found[id]], {}
        for _, key in ipairs(localKeys) do
            if group[key] ~= nil then params[key] = clone(group[key]) end
        end
        local projected, status = components(group, budget)
        out[#out + 1] = {correction_id=id, name=type(group.CorrectionName) == 'string' and group.CorrectionName or '',
            geometry_ready=M.geometryReady(group), params=params,
            components=projected, components_status=status}
    end
    return out
end
-- Informational only: never used by geometryReady, preflight or any write gate.
-- Keep this deterministic v2 contract in sync with masks.capability_boundary.
function M.capabilityBoundary(apiPresent)
    local function entry(state, reason)
        return {host_verified=false, support_state=state,
            fallback_handoff={target='lightroom_manual_refinement', guide='mask.guide',
                auto_execute=false, reason=reason}}
    end
    local out = {schema_version=2, host_verified=false, types={}, boolean_operations={}, local_params={}}
    for kind, spec in pairs(types) do
        if apiPresent == false then
            out.types[kind] = entry('api_missing',
                'Required createNewMask/getDevelopSettings API is absent; this is not host type support evidence.')
        elseif spec[1] ~= 'aiSelection' then
            out.types[kind] = entry('not_expressed',
                'The product accepts a tool type but no geometry/range arguments; non-Mask/Image geometry is unverified.')
        else
            out.types[kind] = entry('host_unverified', apiPresent == true and
                'API presence is not host verification; complete Mask/Image readback is still required.' or
                'Host behavior is unverified; API availability has not been observed for this response.')
        end
    end
    out.geometry = entry('not_expressed',
        'Geometry coordinates, strokes and shapes are not writable in the product contract; only complete Mask/Image is geometry-ready.')
    out.range = entry('not_expressed',
        'Color/luminance/depth range selection arguments are not expressed by the product contract.')
    for _, operation in ipairs({'Add', 'Subtract', 'Intersect'}) do
        out.boolean_operations[operation] = entry('not_expressed',
            'Boolean mask composition is not expressed by the product contract; refine manually in Lightroom.')
    end
    out.local_params.LocalGrain = entry('not_expressed',
        'LocalGrain is outside the 16 Local parameter allowlist; this is not a claim that Lightroom lacks it.')
    return out
end
function M.capabilities(version, createPresent, readPresent)
    local out = {lr_version=version, api_present=createPresent and readPresent,
        host_verified=false, types={}}
    for kind, spec in pairs(types) do
        local reason = 'Host unverified; only complete Mask/Image components can establish AI geometry.'
        if not readPresent then reason = 'getDevelopSettings API is absent.'
        elseif not createPresent then reason = 'createNewMask API is absent.'
        elseif spec[1] ~= 'aiSelection' then
            reason = 'Interactive tool only; no geometry arguments and non-AI geometry schema is unverified.'
        end
        -- Frozen legacy spelling: unsupported here ONLY means the API is absent.
        out.types[kind] = {status=out.api_present and 'unprobed' or 'unsupported', reason=reason}
    end
    out.boundary_v2 = M.capabilityBoundary(out.api_present)
    return out
end
function M.progress(job)
    return {phase='preflight', type=job.action == 'mask_create' and job.mask.type or 'existing',
        creation='not_requested', adjustment='not_requested', geometry_ready=false,
        panel_verified=false, coverage_verified=false}
end
function M.preflight(settings, job, fail)
    local found, groups = index(settings, true, fail)
    if job.action == 'mask_update' then
        local n = found[job.mask.correction_id]
        if not n then fail('mask_not_found') end
        if not M.geometryReady(groups[n]) then fail('mask_geometry_pending') end
    end
end
local function top(settings)
    local result = {}
    for key, value in pairs(settings) do
        if key ~= GROUPS and key ~= 'HasSettings' and key ~= 'UUID' then result[key] = value end
    end
    return result
end
local function preserved(before, actual, equal)
    return equal(top(before), top(actual))
end
function M.sameSettings(a, b, equal)
    return preserved(a, b, equal) and equal(a[GROUPS], b[GROUPS])
end
local sameSettings = M.sameSettings
local function valuesMatch(a, b)
    return Params.finite(a) and Params.finite(b) and math.abs(a - b) <= 1e-6
end
local function targetMatches(expected, actual, params, equal)
    if not object(actual) then return false end
    local detached = clone(actual)
    for key, value in pairs(params) do
        if not valuesMatch(actual[key], value) then return false end
        detached[key] = expected[key]
    end
    return equal(expected, detached)
end
-- h contains pure helpers owned by the executor; Run contains every SDK boundary.
function M.apply(run, job, before, ref, h)
    local fail, equal = h.fail, h.equal
    local progress = run.maskProgress
    local oldIds, oldGroups = index(before.settings, true, fail)
    local id, geometrySettings = job.mask.correction_id, before.settings
    local function guard() run:maskGuard(ref) end
    local function read()
        guard()
        local snapshot = run:readPhoto(ref)
        guard()
        h.bound(snapshot)
        return snapshot
    end
    if job.action == 'mask_create' then
        local spec = types[job.mask.type]
        guard()
        -- Full final optimistic comparison, not CAS: SDK calls can themselves yield.
        local latest = run:invoke(ref.photo, 'getDevelopSettings')
        if not equal(latest, before.settings) then fail('stale_snapshot') end
        guard()
        latest = run:invoke(ref.photo, 'getDevelopSettings')
        if not equal(latest, before.settings) then fail('stale_snapshot') end
        -- Revalidate AFTER the final getter: it may have yielded to a different
        -- selection (including the master), protection change or expired token.
        local started = run:maskGuard(ref)
        -- The 15s creation budget starts here, after pre-create reads/guards.
        -- It includes createNewMask, polling/getters/guards, budget calculation,
        -- write-gate wait and the final attachment guard. Readback/finalization
        -- remain under the original 30s token TTL. SDK calls cannot be preempted.
        run.maskDeadline = started + 15
        progress.phase, progress.creation = 'create_requested', 'requested'
        run:noteWrite(ref, 'createNewMask', job.mask.type)
        run.mayHaveWritten = true
        -- Exactly two documented arguments. Never consume an undocumented return ID.
        run:call(run.controller.createNewMask, spec[1], spec[2])
        guard()
        local function observe(current)
            h.bound(current)
            local ids, groups = index(current.settings, true, fail)
            if not preserved(before.settings, current.settings, equal) then fail('mask_readback_mismatch') end
            for oldId, n in pairs(oldIds) do
                if not ids[oldId] or not equal(oldGroups[n], groups[ids[oldId]]) then fail('mask_readback_mismatch') end
            end
            local added, candidate = 0, nil
            for newId in pairs(ids) do
                if not oldIds[newId] then added, candidate = added + 1, newId end
            end
            if added > 1 or (id and candidate and id ~= candidate) then fail('mask_ambiguous') end
            if candidate then
                if not text(candidate, 4096) then fail('result_invalid') end
                id, progress.correction_id = candidate, candidate
            end
        end
        for poll = 0, 300 do
            guard()
            local first, firstStable = run:maskPollSample(ref, observe)
            guard()
            local current, stable = run:maskPollSample(ref, observe)
            guard() -- Samples all deadlines AFTER the potentially slow reads.
            local ids, groups = index(current.settings, true, fail)
            -- Only the revision race within these explicit samples is transient;
            -- guards/observe/SDK exceptions are never caught or reclassified.
            if firstStable and stable and first.lastEditTime == current.lastEditTime
                and first.editCount == current.editCount and sameSettings(first.settings, current.settings, equal)
                and id and ids[id] and spec[1] == 'aiSelection' and M.geometryReady(groups[ids[id]]) then
                geometrySettings = current.settings
                progress.creation = 'verified'
                break
            end
            if poll == 300 then fail('mask_geometry_pending') end
            run:sleep(); guard()
        end
    else
        progress.correction_id = id
    end
    local ids, groups = index(geometrySettings, true, fail)
    local n = ids[id]
    if not n then fail('mask_not_found') end
    if not M.geometryReady(groups[n]) then fail('mask_geometry_pending') end
    progress.phase, progress.geometry_ready = 'geometry_ready', true
    local expected = clone(geometrySettings)
    local expectedGroup = expected[GROUPS][n]
    for key, value in pairs(job.params) do expectedGroup[key] = value end
    if job.mask.name ~= nil then expectedGroup.CorrectionName = job.mask.name end
    h.budget(expected) -- Bound the real AI geometry and complete patch before attachment.
    local done, entered = false, false
    guard()
    run:invoke(ref.catalog, 'withWriteAccessDo', 'Palantir native mask adjustment', function()
        -- A repeated SDK callback must never attach a second time, even after failure.
        if entered then fail('mask_ambiguous') end
        entered = true
        guard()
        local first = run:invoke(ref.photo, 'getDevelopSettings')
        if not sameSettings(first, geometrySettings, equal) then fail('mask_readback_mismatch') end
        guard()
        local fresh = clone(run:invoke(ref.photo, 'getDevelopSettings'))
        guard() -- The getter itself may yield selection/module/generation changes.
        if not sameSettings(fresh, geometrySettings, equal) then fail('mask_readback_mismatch') end
        -- Fixed final sample + guard, not recursive attempts to manufacture CAS.
        -- The final getter may yield too: observed identity/protection/TTL loss
        -- must stop the write, even though the following guard is itself not a lock.
        fresh = clone(run:invoke(ref.photo, 'getDevelopSettings'))
        if not sameSettings(fresh, geometrySettings, equal) then fail('mask_readback_mismatch') end
        guard()
        local freshIds, freshGroups = index(fresh, true, fail)
        local target = freshIds[id]
        if not target or not M.geometryReady(freshGroups[target]) then fail('mask_geometry_pending') end
        local patched = clone(freshGroups)
        for key, value in pairs(job.params) do patched[target][key] = value end
        if job.mask.name ~= nil then patched[target].CorrectionName = job.mask.name end
        if not equal(patched, freshGroups) then
            run.maskDeadline = nil -- Admission checked by final guard; no further 15s budget.
            progress.phase, progress.adjustment = 'adjustment_requested', 'requested'
            run:noteWrite(ref, 'applyDevelopSettings', GROUPS)
            run.mayHaveWritten = true
            -- Handle-addressed write; all unknown fields survive. No global setters.
            run:invoke(ref.photo, 'applyDevelopSettings', {[GROUPS]=patched})
        end
        run.maskDeadline = nil -- Same-value update/attachment still proceeds to verified readback.
        guard()
        done = true
    end)
    guard()
    if not done then fail('sdk_error') end
    progress.phase = 'readback'
    local function verify(snapshot)
        if not preserved(expected, snapshot.settings, equal) then fail('mask_readback_mismatch') end
        local actualIds, actualGroups = index(snapshot.settings, true, fail)
        if not equal(ids, actualIds) then fail('mask_readback_mismatch') end
        for key, group in ipairs(expected[GROUPS]) do
            if key == n then
                if not targetMatches(group, actualGroups[key], job.params, equal)
                    or not M.geometryReady(actualGroups[key]) then fail('mask_readback_mismatch') end
            elseif not equal(group, actualGroups[key]) then fail('mask_readback_mismatch') end
        end
    end
    -- Finish yielding master evidence BEFORE the final consecutive target reads.
    -- Otherwise edits during master observation could make an issued snapshot stale.
    run:maskMasterEvidence(ref)
    local first = read(); verify(first)
    run:sleep(); guard()
    local second = read(); verify(second)
    -- Only LR's two bookkeeping keys may vary between the consecutive reads.
    if not sameSettings(first.settings, second.settings, equal) then fail('mask_readback_mismatch') end
    if first.lastEditTime ~= second.lastEditTime or first.editCount ~= second.editCount then fail('snapshot_unstable') end
    -- The executor closes this evidence with maskFinalize before issuing a token.
    progress.adjustment = 'verified'
    return second, {correction_id=id, type=progress.type, creation=progress.creation,
        adjustment='verified', geometry_ready=true, panel_verified=false, coverage_verified=false}
end
return M
