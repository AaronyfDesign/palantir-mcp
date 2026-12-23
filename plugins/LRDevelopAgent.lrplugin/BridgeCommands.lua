-- Synchronous executor for a caller-owned LrTasks async task. No SDK work at require time.
-- ctx.alive must be a non-yielding state predicate, including in the final read/write tail.
local Params = require 'Params'
local Json = require 'Json'
local M = {}
-- Extend controller traversal without changing the public scalar vocabulary.
local controllerParams = {}
for _, vocabulary in ipairs({Params.list, Params.relativeWb, Params.modes}) do
    for _, def in ipairs(vocabulary) do controllerParams[#controllerParams+1] = def end
end
-- Candidate member names, not a declaration of supported APIs or signatures.
-- A2 gate version 2 (versioned review approved 2026-11-22): only the four
-- documented public photo methods decide capability. The two remaining names
-- stay observation-only: an internal query name and a creation parameter key.
M.snapshotProbeMethods = {'createDevelopSnapshot', 'getDevelopSnapshots', 'applyDevelopSnapshot',
    'deleteDevelopSnapshot'}
M.snapshotProbeObservations = {'copySettingsForSnapshot', 'snapshotName'}
local TTL, SETTLE, MODULE_POLLS = 30, .05, 20
-- SDK 14.3 LrDevelopController.setTrackingDelay documents default automatic
-- tracking of 2s (also Sample Plugins/remote_slider_control/RunDemo.lua).
-- Observe across that window, without changing global tracking or retrying setters.
-- Four seconds is an engineering bound, NOT a host commit/render or <=2s SLA.
local READBACK_BUDGET, READBACK_POLLS = 4, 81
-- Wire contract shared with bridge.py / Bridge.lua: root=0; keys/scalars count.
local MAX_BYTES, WIRE_DEPTH, WORK_SETTINGS_RESERVE = 1024 * 1024, 40, 16 * 1024
local executorSequence, previewDirectorySequence = 0, 0
local PREVIEW_BYTES, SELECTION_LIMIT, SELECTION_COUNT_LIMIT, SOURCE_LIMIT = 512 * 1024, 100, 10000, 20
local failureTag = {}
-- Unforgeable capabilities never appear on a wire job or public executor field.
local timingKeys = setmetatable({}, {__mode='k'})
local timingSessions = setmetatable({}, {__mode='k'})
-- D30: local, explicitly scoped experiment only; never enabled by a wire job,
-- preference or the ordinary bridge factory. Host persistence is NOT verified.
local wbProbes = setmetatable({}, {__mode='k'})
local function timing() return require 'SnapshotTimingProbe' end
local function maskWrite(action) return action == 'mask_create' or action == 'mask_update' end
local function observation(action) return action == 'live_selection' or action == 'export_preview' end
-- Lazy pure dependency: legacy actions do not acquire additional SDK/test dependencies.
local function masks() return require 'NativeMasks' end
local function snapshotWrites() return require 'SnapshotWriteProbe' end

local function fail(code, mismatches)
    error({[failureTag]=true, code=code, readback_mismatches=mismatches}, 0)
end
local function object(value)
    return type(value) == 'table' or type(value) == 'userdata'
end
local function method(value, name)
    if not object(value) or type(value[name]) ~= 'function' then fail('sdk_unavailable') end
    return value[name]
end
local function text(value)
    return type(value) == 'string' and value:find('%S') ~= nil
end
local function copy(value, seen)
    if value == Json.null then return value end
    if type(value) ~= 'table' then
        local kind = type(value)
        if kind ~= 'nil' and kind ~= 'string' and kind ~= 'boolean'
            and (kind ~= 'number' or not Params.finite(value)) then fail('snapshot_invalid') end
        return value
    end
    seen = seen or {}
    if seen[value] then return seen[value] end
    local out = Json.isArray(value) and Json.array() or {}; seen[value] = out
    for key, item in pairs(value) do
        local kind = type(key)
        if kind ~= 'string' and kind ~= 'number' and kind ~= 'boolean' then fail('snapshot_invalid') end
        out[key] = copy(item, seen)
    end
    return out
end
local function equal(a, b, seen)
    if type(a) ~= type(b) then return false end
    if type(a) ~= 'table' or a == Json.null or b == Json.null then return a == b end
    if Json.isArray(a) ~= Json.isArray(b) then return false end
    seen = seen or {}
    if seen[a] and seen[a][b] then return true end
    seen[a] = seen[a] or {}; seen[a][b] = true
    for key, value in pairs(a) do
        if not equal(value, rawget(b, key), seen) then return false end
    end
    for key in pairs(b) do if rawget(a, key) == nil then return false end end
    return true
end
local function importSDK(name)
    if type(import) ~= 'function' then return nil end
    -- Namespace import cannot yield. All actual SDK/callback work uses LrTasks.pcall.
    local ok, value = pcall(import, name)
    if ok and object(value) then return value end
end
local function singleton(array)
    if type(array) ~= 'table' or not object(array[1]) then return nil end
    for key in pairs(array) do if key ~= 1 then return nil end end
    return array[1]
end
local function sameTarget(a, b)
    return a.catalog_id == b.catalog_id and a.photo_id == b.photo_id and a.path == b.path
end
local function sameIdentity(a, b)
    return sameTarget(a, b) and a.is_virtual_copy == b.is_virtual_copy and a.copy_name == b.copy_name
end
local function sameState(a, b)
    return sameIdentity(a, b) and equal(a.settings, b.settings)
        and a.lastEditTime == b.lastEditTime and a.editCount == b.editCount
end
local protectedNames = {'保护', '锁定', '勿改', '只读', '留档', 'protected', 'locked', 'readonly', 'do-not-edit'}
local function protect(ref)
    local name = ref.copy_name:lower()
    for _, word in ipairs(protectedNames) do
        if name:find(word, 1, true) then fail('protected_photo') end
    end
end

local function validateWorkflow(value)
    if type(value) ~= 'table' or value == Json.null or Json.isArray(value) then fail('invalid_job') end
    local keys = {mode=true, session_id=true, candidate_id=true, version=true, copy_name=true}
    for key in pairs(value) do if not keys[key] then fail('invalid_job') end end
    local modes = {work=true, continue=true, version=true, replay=true}
    if type(value.mode) ~= 'string' or not modes[value.mode] then fail('invalid_job') end
    for _, key in ipairs({'session_id', 'candidate_id'}) do
        local id = value[key]
        if type(id) ~= 'string' or #id < 1 or #id > 40 or id:find('[^a-z0-9_-]') then fail('invalid_job') end
    end
    if value.copy_name ~= nil then
        local cn = value.copy_name
        if type(cn) ~= 'string' or #cn > 33 or not cn:find('^Palantir [A-Za-z0-9_-]+$') then fail('invalid_job') end
    end
    if not Params.finite(value.version) or value.version % 1 ~= 0
        or value.version < 0 or value.version > 999999 then fail('invalid_job') end
end
local function workName(workflow, sealed)
    if workflow.copy_name then
        return sealed and (workflow.copy_name .. ' (protected)') or workflow.copy_name
    end
    return 'PLNT|' .. workflow.session_id .. '|' .. workflow.candidate_id
        .. '|v' .. string.format('%06d', workflow.version) .. (sealed and '|protected' or '|work')
end
local function envelope(job, result)
    return {protocol=1, instance_id=job.instance_id, server_epoch=job.server_epoch,
        request_id=job.request_id, result=result}
end
local function checkEnvelope(value, reserve)
    local budget, numericSlack = MAX_BYTES, 0
    local function visit(item, depth)
        budget = budget - 1 - (type(item) == 'string' and #item or 0)
        if depth > WIRE_DEPTH or budget < 0 then fail('result_invalid') end
        if type(item) == 'table' and item ~= Json.null then
            for key, child in pairs(item) do
                if type(key) == 'string' then visit(key, depth + 1) end
                visit(child, depth + 1)
            end
        elseif reserve and type(item) == 'number' then
            numericSlack = numericSlack + math.max(0, 24 - #Json.encode(item))
        end
    end
    visit(value, 0) -- Also bounds cycles before recursive JSON encoding.
    if #Json.encode(value) + (reserve or 0) + numericSlack > MAX_BYTES then fail('result_invalid') end
end
local function workBudget(job, before, masterSettings, writes, goals)
    -- Match Python's worst-case metadata: six encoded bytes per character, not
    -- ASCII placeholders. IDs, tokens and backup paths can grow after cloning.
    local unknown, number = string.rep('\0', 4096), -1.7976931348623157e308
    local settings = copy(before.settings)
    for key, value in pairs(goals) do settings[key] = value end
    local params, targets = Params.current(settings), Json.array()
    for _, def in ipairs(controllerParams) do
        if not Params.modesByName[def.name] then params[def.name] = number end
        if writes[def.sdk] ~= nil then
            targets[#targets + 1] = {photo_id=unknown, is_virtual_copy=true, operation='setValue', key=def.sdk}
        end
    end
    for _, def in ipairs(Params.curves) do
        if writes[def.sdk] ~= nil then
            targets[#targets+1] = {photo_id=unknown, is_virtual_copy=true, operation='applyDevelopSettings', key=def.sdk}
        end
    end
    if writes.ToneCurveName2012 ~= nil then
        targets[#targets+1] = {photo_id=unknown, is_virtual_copy=true, operation='applyDevelopSettings', key='ToneCurveName2012'}
    end
    if writes.EnableToneCurve ~= nil then
        targets[#targets+1] = {photo_id=unknown, is_virtual_copy=true, operation='applyDevelopSettings', key='EnableToneCurve'}
    end
    if job.workflow.mode == 'version' then
        targets[#targets + 1] = {photo_id=unknown, is_virtual_copy=true, operation='setRawMetadata', key='copyName'}
    end
    local snap = {catalog_id=before.catalog_id, path=before.path, photo_id=unknown,
        is_virtual_copy=true, copy_name=job.workflow.mode == 'continue' and before.copy_name
            or workName(job.workflow, job.workflow.mode == 'version'),
        settings=settings, params=params, instance_id=before.instance_id, expected_token=unknown,
        lastEditTime=number, editCount=number}
    local payload = envelope(job, {ok=true, code='ok', changed=true, snapshot=snap,
        source={catalog_id=before.catalog_id, photo_id=before.photo_id, path=before.path},
        sdk_verified=true, history_verified=false, preview_verified=false, backup_path=unknown,
        evidence={master={catalog_id=before.catalog_id, photo_id=unknown, path=before.path,
            before=masterSettings, after=masterSettings}, write_targets=targets}})
    payload.server_epoch, payload.request_id = unknown, string.rep('x', 80)
    checkEnvelope(payload, 3 * WORK_SETTINGS_RESERVE)
end
local Run = {}
Run.__index = Run
function Run:alive()
    if self.ctx.alive() ~= true or (self.timingSession and self.timingSession.cancelled) then fail('cancelled') end
end
function Run:call(fn, ...)
    self:alive()
    local result = fn(...)
    self:alive() -- SDK getters, selection, module changes and writes may all yield.
    return result
end
function Run:invoke(value, name, ...)
    return self:call(method(value, name), value, ...)
end
function Run:sdk(name)
    local value = importSDK(name)
    self:alive()
    if not value then fail('sdk_unavailable') end
    return value
end
function Run:now()
    local time = self:call(method(self.date, 'currentTime'))
    if not Params.finite(time) then fail('sdk_unavailable') end
    return time -- LrDate's epoch is irrelevant to this relative TTL.
end
function Run:sleep(seconds)
    self:call(method(self.tasks, 'sleep'), seconds or SETTLE)
end
function Run:unexpired()
    local age = self:now() - self.issuedAt
    if age < 0 or age >= TTL then fail('token_expired') end
end
function Run:raw(photo, key)
    return self:invoke(photo, 'getRawMetadata', key)
end
function Run:id(photo)
    if not object(photo) then fail('snapshot_invalid') end
    local id = photo.localIdentifier
    if id == nil then id = self:raw(photo, 'uuid') end
    if (type(id) ~= 'string' and not Params.finite(id)) or tostring(id) == '' then fail('snapshot_invalid') end
    return tostring(id)
end
function Run:identity(catalog, photo, catalogId)
    local name
    if type(photo.getFormattedMetadata) == 'function' then
        name = self:invoke(photo, 'getFormattedMetadata', 'copyName')
    else
        name = self:raw(photo, 'copyName')
    end
    local ref = {catalog=catalog, photo=photo, catalog_id=catalogId, photo_id=self:id(photo),
        path=self:raw(photo, 'path'), is_virtual_copy=self:raw(photo, 'isVirtualCopy'), copy_name=name}
    if name == nil and ref.is_virtual_copy == false then ref.copy_name = '' end
    if not text(ref.catalog_id) or not text(ref.path) or type(ref.is_virtual_copy) ~= 'boolean'
        or type(ref.copy_name) ~= 'string' then fail('snapshot_invalid') end
    return ref
end
function Run:selectionState(single)
    local cat = self:call(method(self.application, 'activeCatalog'))
    if not object(cat) then fail('no_catalog') end
    local catalogId = self:invoke(cat, 'getPath')
    local photo = self:invoke(cat, 'getTargetPhoto')
    local selected = self:invoke(cat, 'getTargetPhotos')
    if type(selected) ~= 'table' then fail('selection_ambiguous') end
    local only = singleton(selected)
    if photo == nil then
        if next(selected) == nil then fail('no_selection') end
        if not only then fail('selection_ambiguous') end
        photo = only
    end
    if single then
        if not only then fail('multiple_selection') end
        if self:id(only) ~= self:id(photo) then fail('selection_ambiguous') end
    end
    local id, ids = self:id(photo), {}
    for _, item in pairs(selected) do
        local selectedId = self:id(item)
        if ids[selectedId] then fail('selection_ambiguous') end
        ids[selectedId] = true
    end
    if not ids[id] then fail('selection_ambiguous') end
    return {catalog=cat, photo=photo, catalog_id=catalogId, photo_id=id, selected_ids=ids}
end
function Run:assertSelection(ref, single, code)
    local current = self:selectionState(single)
    if current.catalog_id ~= ref.catalog_id or current.photo_id ~= ref.photo_id
        or not equal(current.selected_ids, ref.selected_ids) then fail(code or 'target_mismatch') end
end
function Run:selection(single)
    local state = self:selectionState(single)
    local ref = self:identity(state.catalog, state.photo, state.catalog_id)
    ref.selected_ids = state.selected_ids
    -- Metadata getters may yield AFTER the initial primary/selection reads.
    self:assertSelection(ref, single)
    return ref
end
local selectionFailures = {no_catalog=true, no_selection=true, selection_ambiguous=true,
    multiple_selection=true, target_mismatch=true, snapshot_invalid=true}
function Run:guard(ref, single, code, writable)
    local ok, current = self.tasks.pcall(function() return self:selection(single) end)
    self:alive()
    if not ok then
        if code == 'snapshot_unstable' and type(current) == 'table' and current[failureTag]
            and selectionFailures[current.code] then fail(code) end
        error(current, 0)
    end
    if not sameIdentity(current, ref) or not equal(current.selected_ids, ref.selected_ids) then
        fail(code or 'target_mismatch')
    end
    if writable then
        self:writable(current)
        if self.timingSession then self:timingOwned(current) end
    end
    return current
end
function Run:revision(photo)
    local out = {}
    for _, key in ipairs({'lastEditTime', 'editCount'}) do
        local ok, value = self.tasks.pcall(function() return self:raw(photo, key) end)
        self:alive()
        -- Optional SDK fields are weak observations, not a promised revision ID.
        if ok and Params.finite(value) then out[key] = value end
    end
    return out
end
function Run:readPhoto(ref)
    local revision = self:revision(ref.photo)
    local settings = self:invoke(ref.photo, 'getDevelopSettings')
    if type(settings) ~= 'table' then fail('snapshot_invalid') end
    settings = copy(settings) -- SDKs may reuse and mutate nested tables between reads.
    local after = self:revision(ref.photo)
    if not equal(revision, after) then fail('snapshot_unstable') end
    return {catalog_id=ref.catalog_id, photo_id=ref.photo_id, path=ref.path,
        is_virtual_copy=ref.is_virtual_copy, copy_name=ref.copy_name,
        settings=settings, params=Params.current(settings), lastEditTime=after.lastEditTime,
        editCount=after.editCount, instance_id=self.ctx.instanceId}
end
function Run:stable(single, expected, identityCode)
    local ref = self:selection(single)
    if expected and not sameIdentity(ref, expected) then fail(identityCode or 'target_mismatch') end
    if self:call(method(self.files, 'exists'), ref.path) ~= 'file' then fail('file_unavailable') end
    local first = self:readPhoto(ref)
    self:guard(ref, single, 'snapshot_unstable')
    self:sleep()
    local nextRef = self:guard(ref, single, 'snapshot_unstable')
    local second = self:readPhoto(nextRef)
    self:guard(nextRef, single, 'snapshot_unstable')
    if not sameState(first, second) then fail('snapshot_unstable') end
    return second, nextRef
end
-- F1-only observations; snapshot, pre-write stable() and D6 retain their contracts.
function Run:readbackTime()
    local now = self:now() -- ONE latest sample owns TTL, rollback and deadline checks.
    local age = now - self.issuedAt
    if age < 0 or age >= TTL or (self.readbackLastTime and now < self.readbackLastTime) then
        fail('token_expired')
    end
    self.readbackLastTime = now
    self.readbackDeadline = self.readbackDeadline or now + READBACK_BUDGET
    if now >= self.readbackDeadline then fail('readback_mismatch', self.readbackMismatches) end
    return now, self.readbackDeadline - now
end
function Run:readbackRevision(photo)
    self:readbackTime()
    local out = {}
    for _, key in ipairs({'lastEditTime', 'editCount'}) do
        local ok, value = self.tasks.pcall(function() return self:raw(photo, key) end)
        self:alive()
        -- Outside the optional-field pcall: expiry/cancellation must never be swallowed.
        self:readbackTime()
        if ok and Params.finite(value) then out[key] = value end
    end
    return out
end
function Run:readbackSample(ref, observe)
    local revision = self:readbackRevision(ref.photo)
    local settings = self:invoke(ref.photo, 'getDevelopSettings')
    if type(settings) ~= 'table' then fail('snapshot_invalid') end
    settings = copy(settings)
    observe(settings) -- Inspect EVERY detached sample, before yielding trailing revisions.
    self:readbackTime() -- A slow getter cannot admit another revision/guard after expiry.
    local after = self:readbackRevision(ref.photo)
    return {catalog_id=ref.catalog_id, photo_id=ref.photo_id, path=ref.path,
        is_virtual_copy=ref.is_virtual_copy, copy_name=ref.copy_name,
        settings=settings, params=Params.current(settings), lastEditTime=after.lastEditTime,
        editCount=after.editCount, instance_id=self.ctx.instanceId}, equal(revision, after)
end
-- Lightroom Classic asynchronously swaps color/grayscale mixer companion keys
-- across polls when ConvertToGrayscale toggles. Allow only these known
-- companion keys to settle in the background check while keeping consecutive
-- sameState() and readbackFinalize() full-state verification strict.
local GRAYSCALE_COMPANION_KEYS = {
    AutoGrayscaleMix=true, EnableColorAdjustments=true, EnableGrayscaleMix=true,
    Look=true, Saturation=true, Vibrance=true,
}
for _, channel in ipairs({'Red', 'Orange', 'Yellow', 'Green', 'Aqua', 'Blue', 'Purple', 'Magenta'}) do
    GRAYSCALE_COMPANION_KEYS['GrayMixer' .. channel] = true
    GRAYSCALE_COMPANION_KEYS['HueAdjustment' .. channel] = true
    GRAYSCALE_COMPANION_KEYS['SaturationAdjustment' .. channel] = true
    GRAYSCALE_COMPANION_KEYS['LuminanceAdjustment' .. channel] = true
end
local function backgroundExempt(goals, key)
    return goals[key] ~= nil or (goals.ConvertToGrayscale ~= nil and GRAYSCALE_COMPANION_KEYS[key] == true)
end
function Run:converged(ref, goals)
    self:readbackTime()
    local background, previous, currentMismatches
    local function observe(settings)
        -- Legacy stable() allowed stable SDK growth AFTER setters. Anchor the
        -- non-goal background to the FIRST post-write sample, even if its weak
        -- revisions race; never reset it to hide a transient unrelated change.
        if self.curveBefore then
            for key, value in pairs(self.curveBefore) do
                if not backgroundExempt(goals, key) and not equal(value, settings[key]) then fail('snapshot_unstable') end
            end
            for key, value in pairs(settings) do
                if not backgroundExempt(goals, key) and not equal(value, self.curveBefore[key]) then fail('snapshot_unstable') end
            end
        end
        if background then
            for key, value in pairs(background) do
                if not backgroundExempt(goals, key) and not equal(value, settings[key]) then fail('snapshot_unstable') end
            end
            for key, value in pairs(settings) do
                if not backgroundExempt(goals, key) and not equal(value, background[key]) then fail('snapshot_unstable') end
            end
        else background = settings end
        currentMismatches = {}
        for key, expected in pairs(goals) do
            local value = settings[key]
            local matches = Params.valueEqual(key, value, expected)
            if not matches then currentMismatches[key] = {expected=expected, actual=copy(value)} end
        end
        if next(currentMismatches) then self.readbackMismatches = currentMismatches end
    end
    for poll = 1, READBACK_POLLS do
        self:readbackTime()
        self:writeGuard(ref)
        self:readbackTime() -- Do not start another settings read after a slow guard.
        if poll == 1 then
            -- Preserve stable()'s pre-read file check within the same F1 budget.
            local exists = self:call(method(self.files, 'exists'), ref.path)
            self:readbackTime() -- A slow exists must not admit any revision/settings read.
            if exists ~= 'file' then fail('file_unavailable') end
        end
        local actual, consistent = self:readbackSample(ref, observe)
        self:guard(ref, true, 'snapshot_unstable', true)
        local _, left = self:readbackTime()
        if consistent and previous and sameState(previous, actual) and not next(currentMismatches) then
            return actual
        end
        previous = consistent and actual or nil
        if poll < READBACK_POLLS then self:sleep(math.min(SETTLE, left)) end
    end
    fail('readback_mismatch', self.readbackMismatches)
end
function Run:readbackFinalize(job, expected, ref)
    local writable = not job.workflow or job.workflow.mode ~= 'version'
    local function guard()
        self:readbackTime()
        self:guard(ref, true, 'snapshot_unstable', writable)
        self:readbackTime()
        if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
        self:readbackTime()
        self:assertSelection(ref, true, 'snapshot_unstable')
        self:readbackTime()
    end
    local function matches(settings)
        if not equal(expected.settings, settings) then fail('snapshot_unstable') end
    end
    -- Fixed closing sequence AFTER D5 sealing/master evidence, not another retry loop.
    guard()
    local checked, consistent = self:readbackSample(ref, matches)
    if not consistent or not sameState(expected, checked) then fail('snapshot_unstable') end
    local issuedAt = self:readbackTime() -- Conservative issuance time, BEFORE closing witnesses.
    guard()
    local revision = self:readbackRevision(ref.photo)
    if revision.lastEditTime ~= checked.lastEditTime or revision.editCount ~= checked.editCount then
        fail('snapshot_unstable')
    end
    -- FINAL SETTINGS WITNESS, followed by exactly one deadline/TTL clock below.
    -- A slow getter must fail even when its captured settings match. No recursive
    -- guard/read/clock sequence: races inside the final SDK/clock remain non-CAS.
    local settings = self:invoke(ref.photo, 'getDevelopSettings')
    if type(settings) ~= 'table' then fail('snapshot_invalid') end
    checked.settings = copy(settings)
    checked.params = Params.current(checked.settings)
    matches(checked.settings)
    self:readbackTime() -- Same deadline and original token TTL, never issue() or renew here.
    self:alive() -- Non-yielding; only pure token bookkeeping follows the final clock.
    self.owner.counter = self.owner.counter + 1
    checked.expected_token = self.ctx.instanceId .. ':' .. self.owner.sequence .. ':' .. self.owner.counter
    self.owner.latest = {snapshot=copy(checked), token=checked.expected_token, epoch=job.server_epoch, issuedAt=issuedAt}
    return checked
end
function Run:unchanged(before, ref, readonly)
    local actual, current = self:stable(true, ref)
    if not sameState(before, actual) then fail('stale_snapshot') end
    if not readonly then self:writable(actual) end
    return actual, current
end
function Run:issue(snapshot, epoch)
    local issuedAt = self:now()
    self.owner.counter = self.owner.counter + 1
    snapshot.expected_token = self.ctx.instanceId .. ':' .. self.owner.sequence .. ':' .. self.owner.counter
    self.owner.latest = {snapshot=copy(snapshot), token=snapshot.expected_token, epoch=epoch, issuedAt=issuedAt}
    return snapshot
end

-- D4 is an observation of the exact selection, not a path lookup or a token refresh.
-- getTargetPhotos may describe the filmstrip when nothing is selected: never infer
-- a primary from that list (unlike the legacy snapshot's singleton fallback).
function Run:sidecarSelection()
    local cat = self:call(method(self.application, 'activeCatalog'))
    if not object(cat) then fail('no_catalog') end
    local catalogId = self:invoke(cat, 'getPath')
    if not text(catalogId) or #catalogId > 4096 then fail('snapshot_invalid') end
    local primary = self:invoke(cat, 'getTargetPhoto')
    local selected = self:invoke(cat, 'getTargetPhotos')
    if type(selected) ~= 'table' then fail('selection_ambiguous') end
    local handles, count = {}, 0
    for key, photo in pairs(selected) do
        count = count + 1
        if count > 100 then fail('multiple_selection') end
        if type(key) ~= 'number' or key % 1 ~= 0 or key < 1 or key > 100
            or not object(photo) then fail('selection_ambiguous') end
        handles[key] = photo -- Detach the SDK's potentially shared selection array.
    end
    if count == 0 then fail('no_selection') end
    if not object(primary) then fail('selection_ambiguous') end
    local ids = {}
    for i = 1, count do
        local photo = handles[i]
        if not photo then fail('selection_ambiguous') end
        local id = self:id(photo)
        if #id > 4096 or ids[id] or photo.catalog ~= cat then fail('selection_ambiguous') end
        ids[id] = photo
    end
    local primaryId = self:id(primary)
    if ids[primaryId] ~= primary then fail('selection_ambiguous') end
    return {catalog=cat, catalog_id=catalogId, photo_id=primaryId, selected_ids=ids, photos=handles}
end
function Run:sidecarGuard(ref)
    local ok, current = self.tasks.pcall(function() return self:sidecarSelection() end)
    self:alive()
    if not ok then
        if type(current) == 'table' and current[failureTag] and selectionFailures[current.code] then
            fail('snapshot_unstable')
        end
        error(current, 0)
    end
    if current.catalog ~= ref.catalog or current.catalog_id ~= ref.catalog_id
        or current.photo_id ~= ref.photo_id then fail('snapshot_unstable') end
    -- Identity is a set, not filmstrip order; also refuse replaced SDK handles.
    for id, photo in pairs(ref.selected_ids) do
        if current.selected_ids[id] ~= photo then fail('snapshot_unstable') end
    end
    for id in pairs(current.selected_ids) do
        if not ref.selected_ids[id] then fail('snapshot_unstable') end
    end
    return current
end
function Run:metadataStatus(photo)
    local ok, value = self.tasks.pcall(function() return self:raw(photo, 'metadataStatus') end)
    self:alive() -- Cancellation must not be swallowed as unavailable metadata.
    -- The enum/GUI meaning is unverified. Preserve bounded strings, never guess.
    if ok and type(value) == 'string' and #value > 0 and #value <= 320 then
        local valid = self.tasks.pcall(function() Json.encode(value) end)
        local _, length = value:gsub('[^\128-\191]', '') -- UTF-8 scalar count after validation.
        if valid and length <= 80 then return value end
    end
    return 'unknown'
end
local function sidecarSettings(value)
    if type(value) ~= 'table' or value == Json.null or Json.isArray(value) then fail('snapshot_invalid') end
    for key in pairs(value) do if type(key) ~= 'string' then fail('snapshot_invalid') end end
    local budget = 1024 * 1024
    local function bounded(item, depth)
        budget = budget - 1 - (type(item) == 'string' and #item or 0)
        if depth > 36 or budget < 0 then fail('snapshot_invalid') end
        if type(item) == 'table' and item ~= Json.null then
            for key, child in pairs(item) do
                bounded(key, depth + 1); bounded(child, depth + 1)
            end
        end
    end
    bounded(value, 0) -- Cycles/deep trees fail before encoding; never truncate settings.
    return Json.decode(Json.encode(value)) -- Full, detached, finite JSON (including null/arrays).
end
function Run:sidecarRead(state)
    local snapshots, paths, identities = {}, {}, {}
    for _, photo in ipairs(state.photos) do
        local ref = self:identity(state.catalog, photo, state.catalog_id)
        local function original(current)
            protect(current)
            local suffix = current.path:lower():match('%.([^./]+)$')
            if current.is_virtual_copy or (suffix ~= 'nef' and suffix ~= 'cr3')
                or self:raw(photo, 'fileFormat') ~= 'RAW' then fail('snapshot_invalid') end
            if self:call(method(self.files, 'exists'), current.path) ~= 'file' then fail('file_unavailable') end
        end
        original(ref)
        local revision = self:revision(photo)
        local settings = self:invoke(photo, 'getDevelopSettings')
        local ok, detached = self.tasks.pcall(function() return sidecarSettings(settings) end)
        if not ok then fail('snapshot_invalid') end
        local status = self:metadataStatus(photo)
        local after = self:identity(state.catalog, photo, state.catalog_id)
        original(after)
        local nextRevision = self:revision(photo)
        if not sameIdentity(ref, after) or not equal(revision, nextRevision)
            or state.selected_ids[ref.photo_id] ~= photo then fail('snapshot_unstable') end
        if paths[ref.path] then fail('selection_ambiguous') end
        paths[ref.path] = true
        identities[ref.photo_id] = {copy_name=ref.copy_name, revision=revision}
        snapshots[ref.photo_id] = {catalog_id=ref.catalog_id, photo_id=ref.photo_id, path=ref.path,
            is_virtual_copy=false, settings=detached, metadata_status=status}
    end
    self:sidecarGuard(state)
    return snapshots, paths, identities
end
function Run:sidecarSnapshot(job)
    local selection = self:sidecarSelection()
    local first, paths, identities = self:sidecarRead(selection)
    if not paths[job.path] then fail('target_mismatch') end
    self:sleep()
    local current = self:sidecarGuard(selection)
    local second, _, nextIdentities = self:sidecarRead(current)
    local photos = {}
    for _, photo in ipairs(selection.photos) do
        local id = self:id(photo)
        local a, b = first[id], second[id]
        if not a or not b or not sameIdentity(a, b) or not equal(identities[id], nextIdentities[id])
            or Json.encode(a.settings) ~= Json.encode(b.settings) then
            fail('snapshot_unstable')
        end
        photos[#photos + 1] = b
    end
    self:sidecarGuard(selection)
    return {ok=true, code='ok', may_have_written=false, photos=photos,
        primary_photo_id=selection.photo_id, instance_id=self.ctx.instanceId}
end

-- These observations never issue, consume, clear or renew an Apply token.
local function boundedText(value, limit, empty)
    return type(value) == 'string' and #value <= limit and not value:find('%c')
        and not value:find('\194[\128-\159]') and (empty or value:find('%S') ~= nil)
end
function Run:safeText(value, limit, empty)
    if not boundedText(value, limit, empty) then return nil end
    local ok = self.tasks.pcall(Json.encode, value)
    self:alive()
    if ok then return value end
end
local function readPath(path)
    if not boundedText(path, 4096) then return false end
    local normalized = path:gsub('\\', '/')
    local absolute = normalized:sub(1, 1) == '/' or normalized:sub(1, 2) == '//'
        or normalized:match('^%a:/') ~= nil
    if not absolute then return false end
    for part in normalized:gmatch('[^/]+') do if part == '..' then return false end end
    return true
end
function Run:livePhoto(catalog, photo, catalogId)
    local ref = self:identity(catalog, photo, catalogId)
    if not self:safeText(ref.photo_id, 4096) or not self:safeText(ref.path, 4096) or not readPath(ref.path)
        or not self:safeText(ref.copy_name, 4096, true)
        or (photo.catalog ~= nil and photo.catalog ~= catalog) then fail('snapshot_invalid') end
    local ok, format = self.tasks.pcall(function() return self:raw(photo, 'fileFormat') end)
    self:alive()
    return {photo_id=ref.photo_id, path=ref.path, is_virtual_copy=ref.is_virtual_copy,
        copy_name=ref.copy_name, file_format=ok and self:safeText(format, 80) or 'unknown'}
end
function Run:activeSources(catalog)
    local out = Json.array()
    local ok, sources = self.tasks.pcall(function() return self:invoke(catalog, 'getActiveSources') end)
    self:alive() -- Optional getters must never swallow cancellation.
    if not ok or type(sources) ~= 'table' then return out end
    local handles = {}
    for i = 1, SOURCE_LIMIT do handles[i] = rawget(sources, i) end
    for i = 1, SOURCE_LIMIT do
        local source = handles[i]
        if source ~= nil then
            local good, item = self.tasks.pcall(function()
                if not object(source) then return nil end
                local value = {kind='unknown', name='unknown', path=Json.null}
                for _, field in ipairs({{'type', 'kind', 80}, {'getName', 'name', 4096}, {'getPath', 'path', 4096}}) do
                    if type(source[field[1]]) == 'function' then
                        local data = self:invoke(source, field[1])
                        local safe = self:safeText(data, field[3])
                        if field[2] ~= 'path' or (safe and readPath(safe)) then
                            value[field[2]] = safe or value[field[2]]
                        end
                    end
                end
                return value
            end)
            self:alive()
            if good and item then out[#out + 1] = item end
        end
    end
    return out
end
local function liveHandles(selected)
    if type(selected) ~= 'table' or selected == Json.null then fail('selection_ambiguous') end
    local count, maxIndex, handles, overflow = 0, 0, {}, false
    -- Pure bounded detachment, BEFORE any further SDK yield can mutate the list.
    for key in pairs(selected) do
        if count == SELECTION_COUNT_LIMIT then overflow = true; break end
        if not Params.finite(key) or key % 1 ~= 0 or key < 1 then fail('selection_ambiguous') end
        count, maxIndex = count + 1, math.max(maxIndex, key)
    end
    -- A stable empty list is valid even when the catalog has a primary photo.
    if not overflow and maxIndex ~= count then fail('selection_ambiguous') end
    for i = 1, math.min(count, SELECTION_LIMIT) do
        handles[i] = rawget(selected, i)
        if not object(handles[i]) then fail('selection_ambiguous') end
    end
    return {count=count, overflow=overflow, handles=handles, ids={}}
end
function Run:liveAnchor(ref)
    if self:call(method(self.application, 'activeCatalog')) ~= ref.catalog
        or self:invoke(ref.catalog, 'getPath') ~= ref.catalog_id
        or self:invoke(ref.catalog, 'getTargetPhoto') ~= ref.primary then fail('snapshot_unstable') end
end
function Run:liveGuard(ref)
    local ok, err = self.tasks.pcall(function()
        self:liveAnchor(ref)
        if ref.primary ~= nil then
            local current = liveHandles(self:invoke(ref.catalog, 'getTargetPhotos'))
            -- Never query metadata from a returned list until the primary/catalog
            -- sandwich has excluded the nil-primary filmstrip fallback.
            self:liveAnchor(ref)
            local prior = ref.members
            if current.count ~= prior.count or current.overflow ~= prior.overflow then fail('snapshot_unstable') end
            for i, photo in ipairs(prior.handles) do
                if current.handles[i] ~= photo then fail('snapshot_unstable') end
            end
            if self:id(ref.primary) ~= ref.primary_id then fail('snapshot_unstable') end
            for i, photo in ipairs(prior.handles) do
                if self:id(photo) ~= prior.ids[i] then fail('snapshot_unstable') end
            end
            self:liveAnchor(ref)
        end
    end)
    self:alive()
    if not ok then
        if type(err) == 'table' and err[failureTag] and selectionFailures[err.code] then fail('snapshot_unstable') end
        error(err, 0)
    end
    -- Fixed bounded observations, not a selection lock/CAS. Unobserved ABA and
    -- changes beyond the capped handles/count remain outside this witness.
end
function Run:liveSelection(job)
    local catalog = self:call(method(self.application, 'activeCatalog'))
    if not object(catalog) then fail('no_catalog') end
    local catalogId = self:invoke(catalog, 'getPath')
    if not self:safeText(catalogId, 4096) then fail('snapshot_invalid') end
    local primary = self:invoke(catalog, 'getTargetPhoto')
    local ref = {catalog=catalog, catalog_id=catalogId, primary=primary}
    local selection = {catalog_id=catalogId, instance_id=self.ctx.instanceId, has_primary=primary ~= nil,
        primary=Json.null, selection_count=0, truncated=false, selected_photos=Json.array(),
        active_sources=Json.array(), read_only=true}
    if primary ~= nil then
        if not object(primary) then fail('selection_ambiguous') end
        ref.primary_id = self:id(primary)
        self:liveAnchor(ref)
        local selected = self:invoke(catalog, 'getTargetPhotos')
        local captured, members = self.tasks.pcall(liveHandles, selected)
        -- A nil-primary transition wins over even an invalid/empty returned list;
        -- no returned-list ID/UUID/photo metadata precedes this post-getTargetPhotos gate.
        self:liveAnchor(ref)
        if not captured then error(members, 0) end
        if self:id(primary) ~= ref.primary_id then fail('snapshot_unstable') end
        ref.members = members
        for i, photo in ipairs(members.handles) do members.ids[i] = self:id(photo) end
        self:liveGuard(ref) -- Recheck bounded handles/count BEFORE photo metadata.
        selection.primary = self:livePhoto(catalog, primary, catalogId)
        if selection.primary.photo_id ~= ref.primary_id then fail('snapshot_unstable') end
        selection.selection_count = members.count
        selection.truncated = members.overflow or members.count > SELECTION_LIMIT
        local ids, found = {}, false
        for i, photo in ipairs(members.handles) do
            local item = self:livePhoto(catalog, photo, catalogId)
            if item.photo_id ~= members.ids[i] then fail('snapshot_unstable') end
            if ids[item.photo_id] then fail('selection_ambiguous') end
            ids[item.photo_id] = true
            local isPrimary = item.photo_id == selection.primary.photo_id
            if isPrimary and not equal(item, selection.primary) then fail('snapshot_unstable') end
            item.is_primary = isPrimary
            found = found or item.is_primary
            selection.selected_photos[#selection.selected_photos + 1] = item
        end
        if members.count > 0 and not selection.truncated and not found then fail('selection_ambiguous') end
    end -- nil primary: do NOT read getTargetPhotos (it may be the entire filmstrip).
    self:liveGuard(ref)
    selection.active_sources = self:activeSources(catalog)
    self:liveGuard(ref) -- Optional source getters may yield, throw, or change selection.
    local result = {ok=true, code='ok', may_have_written=false, selection=selection}
    checkEnvelope(envelope(job, result))
    return result
end

local function previewSettings(directory, edge)
    return {
        export_destinationType='specificFolder', export_destinationPathPrefix=directory,
        export_destinationPathSuffix='', export_useSubfolder=false,
        LR_export_destinationType='specificFolder', LR_export_destinationPathPrefix=directory,
        LR_export_destinationPathSuffix='', LR_export_useSubfolder=false,
        LR_format='JPEG', LR_export_colorSpace='sRGB', LR_export_quality=0.8, LR_jpeg_useLimitSize=false,
        LR_size_doConstrain=true, LR_size_resizeType='longEdge', LR_size_maxWidth=edge, LR_size_maxHeight=edge,
        LR_size_units='pixels', LR_size_doNotEnlarge=true, LR_outputSharpeningOn=false,
        LR_minimizeEmbeddedMetadata=true, LR_removeLocationMetadata=true, LR_watermarking_enabled=false,
        LR_reimportExportedPhoto=false, LR_renamingTokensOn=true, LR_tokens='{{custom_token}}',
        LR_tokenCustomString='preview', LR_collisionHandling='overwrite',
    }
end
local function cleanExportPath(path)
    if not readPath(path) then return false end
    for part in path:gmatch('[^/\\]+') do if part == '.' or part == '..' then return false end end
    return true
end
function Run:previewGuard(ref)
    local ok, current = self.tasks.pcall(function()
        local catalog = self:call(method(self.application, 'activeCatalog'))
        if not object(catalog) then fail('no_catalog') end
        local photo = self:invoke(catalog, 'getTargetPhoto')
        -- Preview requires an actual primary, NEVER the legacy singleton filmstrip
        -- fallback in selectionState(). Check before reading any photo metadata.
        if not object(photo) or photo == Json.null then fail('no_selection') end
        local catalogId = self:invoke(catalog, 'getPath')
        local function primary()
            if self:call(method(self.application, 'activeCatalog')) ~= catalog
                or self:invoke(catalog, 'getPath') ~= catalogId
                or self:invoke(catalog, 'getTargetPhoto') ~= photo then fail('snapshot_unstable') end
        end
        if ref and (catalog ~= ref.catalog or catalogId ~= ref.catalog_id or photo ~= ref.photo) then
            fail('snapshot_unstable')
        end
        local selected = self:invoke(catalog, 'getTargetPhotos')
        local only = singleton(selected)
        primary() -- getTargetPhotos may yield and return a singleton filmstrip.
        if type(selected) ~= 'table' then fail('selection_ambiguous') end
        if not only then fail('multiple_selection') end
        if self:id(only) ~= self:id(photo) then fail('selection_ambiguous') end
        local value = self:identity(catalog, photo, catalogId)
        value.selected_ids = {[value.photo_id]=true}
        primary() -- Metadata getters can also lose the primary.
        local last = singleton(self:invoke(catalog, 'getTargetPhotos'))
        primary()
        if last ~= only or self:id(last) ~= value.photo_id then fail('snapshot_unstable') end
        primary()
        if ref and (not sameIdentity(value, ref) or not equal(value.selected_ids, ref.selected_ids)) then
            fail('snapshot_unstable')
        end
        return value
    end)
    self:alive()
    if not ok then
        if ref and type(current) == 'table' and current[failureTag] and selectionFailures[current.code] then
            fail('snapshot_unstable')
        end
        error(current, 0)
    end
    return current
end
-- A preview observes full develop state, not just selection/path identity. This
-- witness is private and bounded; it neither issues nor renews an Apply token.
function Run:previewState(ref, expected)
    self:previewGuard(ref)
    if self:call(method(self.files, 'exists'), ref.path) ~= 'file' then fail('file_unavailable') end
    local function revision()
        local value = {}
        for _, key in ipairs({'lastEditTime', 'editCount'}) do
            local item = self:raw(ref.photo, key)
            -- Missing revision fields are allowed, but SDK exceptions/invalid
            -- values must not silently downgrade a preview's drift witness.
            if item ~= nil and not Params.finite(item) then fail('snapshot_invalid') end
            value[key] = item
        end
        return value
    end
    local before = revision()
    local settings = sidecarSettings(self:invoke(ref.photo, 'getDevelopSettings'))
    local after = revision()
    self:previewGuard(ref)
    if not equal(before, after) or (expected and (not equal(expected.settings, settings)
        or not equal(expected.revision, after))) then fail('snapshot_unstable') end
    return {settings=settings, revision=after}
end
function Run:exportPreview(job)
    local ref = self:previewGuard()
    if ref.path ~= job.path then fail('target_mismatch') end
    if self:call(method(self.files, 'exists'), ref.path) ~= 'file' then fail('file_unavailable') end
    local edge = job.max_edge or 1024
    local paths, files = self:sdk('LrPathUtils'), self.files
    local generateUUID = method(self:sdk('LrUUID'), 'generateUUID')
    for _, name in ipairs({'getStandardFilePath', 'child', 'parent'}) do method(paths, name) end
    local create, delete, exists = method(files, 'createAllDirectories'), method(files, 'delete'), method(files, 'exists')
    -- LrExportSession may be a function or an SDK callable with a hidden metatable.
    local imported, factory = pcall(import, 'LrExportSession') -- Non-yielding namespace lookup only.
    self:alive()
    if not imported or (type(factory) ~= 'function' and not object(factory)) then fail('sdk_unavailable') end
    local Jpeg, Base64 = require 'Jpeg', require 'Base64'
    local directory, handle, baseline, snapshotToken
    local ok, result = self.tasks.pcall(function()
        baseline = self:previewState(ref)
        local root = self:call(paths.getStandardFilePath, 'temp')
        if not cleanExportPath(root) then fail('export_failed') end
        for _ = 1, 100 do
            -- SDK-generated private names, not a clock/process/module-local ID.
            -- A fresh UUID per attempt also separates reloads and LR instances.
            local uuid = self:call(generateUUID)
            if type(uuid) ~= 'string' or not uuid:match('^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$') then
                fail('export_failed')
            end
            previewDirectorySequence = previewDirectorySequence + 1
            local leaf = string.format('palantir-preview-%s-%d', uuid, previewDirectorySequence)
            local candidate = self:call(paths.child, root, leaf)
            if not cleanExportPath(candidate) or candidate == root or candidate == ref.path
                or candidate:sub(-#leaf) ~= leaf or self:call(paths.parent, candidate) ~= root then fail('export_failed') end
            if not self:call(exists, candidate) then
                local attempted = false
                local createdOK, created = self.tasks.pcall(function()
                    self:alive()
                    -- Last absence check and create are adjacent: no clock, SDK
                    -- getter, logging, sleep or other yielding work BETWEEN them.
                    -- alive() is explicitly a non-yielding context predicate.
                    if exists(candidate) then return end
                    self:alive()
                    attempted = true
                    return create(candidate)
                end)
                if attempted then
                    -- Confirm ownership even after a partial create/throw/cancel,
                    -- before allowing cancellation to leave this protected scope.
                    -- Only this private, previously absent, attempted directory
                    -- can enter finally. Never delete an unconfirmed path or file.
                    local checked, kind = self.tasks.pcall(exists, candidate)
                    if not checked or (kind and kind ~= 'directory') then fail('export_cleanup_failed') end
                    if kind == 'directory' then directory = candidate end
                    self:alive()
                    if not createdOK or created ~= true or not directory then fail('export_failed') end
                    -- Opaque per-render observation ID, NOT expected_token, a
                    -- settings hash, or permission to apply. No baseline mutation.
                    snapshotToken = 'preview:' .. uuid:lower()
                    break
                elseif not createdOK then error(created, 0) end
            end
        end
        -- UUID isolation + adjacent check/create is the standard-SDK safeguard,
        -- NOT atomic exclusive mkdir. SDK-internal yields / a hostile process
        -- replacing a private path cannot be ruled out without an atomic primitive.
        if not directory then fail('export_failed') end
        self:previewState(ref, baseline)
        -- Like PhotoContext.capture(), always use a fresh sRGB export: thumbnail
        -- cache bytes do not establish current develop state, orientation or gamut.
        -- Keep P7b's direct export path; do not add a redundant thumbnail wait here.
        local session = self:call(factory, {photosToExport={ref.photo}, exportSettings=previewSettings(directory, edge)})
        local export, renditions = method(session, 'doExportOnCurrentTask'), method(session, 'renditions')
        self:previewState(ref, baseline)
        self:call(export, session)
        self:previewState(ref, baseline)
        local count, bytes, width, height = 0
        -- Keep all iterator/wait return values; Run:call intentionally returns only one.
        self:alive()
        local iterator, iteratorState, iteratorKey = renditions(session, {stopOnError=true})
        self:alive()
        local function nextRendition(...)
            self:alive()
            local key, rendition = iterator(...)
            self:alive()
            return key, rendition
        end
        for _, rendition in nextRendition, iteratorState, iteratorKey do
            self:alive()
            count = count + 1
            if count > 1 then fail('export_failed') end
            local wait = method(rendition, 'waitForRender')
            self:alive()
            local rendered, path = wait(rendition)
            self:alive()
            if rendered ~= true or not cleanExportPath(path) or path == ref.path
                or self:call(paths.parent, path) ~= directory then fail('export_failed') end
            if self:call(exists, path) ~= 'file' then fail('export_failed') end
            self:alive()
            handle = io.open(path, 'rb') -- Save the handle BEFORE the trailing cancellation check.
            self:alive()
            if not handle then fail('export_failed') end
            bytes = handle:read(PREVIEW_BYTES + 1)
            self:alive()
            if type(bytes) ~= 'string' or #bytes == 0 then fail('export_failed') end
            if #bytes > PREVIEW_BYTES then fail('export_too_large') end
            width, height = Jpeg.dimensions(bytes)
            if width > edge or height > edge then fail('export_failed') end
        end
        self:alive()
        if count ~= 1 then fail('export_failed') end
        self:previewState(ref, baseline)
        return {ok=true, code='ok', may_have_written=false, preview={catalog_id=ref.catalog_id,
            photo_id=ref.photo_id, path=ref.path, is_virtual_copy=ref.is_virtual_copy, copy_name=ref.copy_name,
            mime_type='image/jpeg', width=width, height=height, size_bytes=#bytes, max_edge=edge,
            base64=Base64.encode(bytes), rendered_by='lightroom_export_session', xmp_applied=true,
            rendered_by_lr=true, color_space='sRGB', snapshot_token=snapshotToken}}
    end)
    -- Finally is deliberately NOT cancellation-gated. Attempt both operations,
    -- then confirm absence even when delete throws/returns a misleading status.
    local closeOK, cleanupOK = true, true
    if handle then
        local closed, value = self.tasks.pcall(function() return handle:close() end)
        closeOK = closed and value ~= nil and value ~= false
    end
    if directory then
        local deleted = self.tasks.pcall(delete, directory)
        local checked, remains = self.tasks.pcall(exists, directory)
        cleanupOK = deleted and checked and not remains
    end
    if not closeOK or not cleanupOK or (not ok and type(result) == 'table'
        and result[failureTag] and result.code == 'export_cleanup_failed') then fail('export_cleanup_failed') end
    self:alive()
    if not ok then
        if type(result) == 'table' and result[failureTag] then error(result, 0) end
        fail('export_failed')
    end
    self:previewState(ref, baseline) -- Cleanup may yield too; reject develop/identity drift afterwards.
    checkEnvelope(envelope(job, result))
    return result
end

local function validateJob(job, ctx)
    if type(job) == 'table' and require('LrOps').isAction(job.action) then
        if job.instance_id ~= ctx.instanceId then fail('instance_mismatch') end
        if not require('LrOps').validateJob(job) then fail('invalid_job') end
        return
    end
    if type(job) == 'table' and observation(job.action) then
        local keys = {protocol=true, instance_id=true, server_epoch=true, request_id=true, action=true}
        if job.action == 'export_preview' then keys.path, keys.max_edge = true, true end
        for key in pairs(job) do if not keys[key] then fail('invalid_job') end end
        local function validText(value, limit)
            return text(value) and #value <= limit and not value:find('%c')
        end
        if job == Json.null or Json.isArray(job) or job.protocol ~= 1
            or not validText(job.instance_id, 256) or not validText(job.request_id, 256)
            or not validText(job.server_epoch, 256) then fail('invalid_job') end
        if job.instance_id ~= ctx.instanceId then fail('instance_mismatch') end
        if job.action == 'export_preview' then
            if not validText(job.path, 4096) or (job.max_edge ~= nil and (not Params.finite(job.max_edge)
                or job.max_edge % 1 ~= 0 or job.max_edge < 256 or job.max_edge > 1280)) then fail('invalid_job') end
        end
        return
    end
    if type(job) ~= 'table' or job.protocol ~= 1 or not text(job.instance_id)
        or not text(job.request_id) or not text(job.path)
        or (not text(job.server_epoch) and not Params.finite(job.server_epoch))
        or (job.action ~= 'snapshot' and job.action ~= 'apply' and job.action ~= 'sidecar_snapshot'
            and job.action ~= 'work_snapshot' and job.action ~= 'work_apply'
            and job.action ~= 'mask_snapshot' and job.action ~= 'snapshot_probe'
            and job.action ~= 'snapshot_write_probe' and not maskWrite(job.action)) then
        fail('invalid_job')
    end
    if job.instance_id ~= ctx.instanceId then fail('instance_mismatch') end
    if job.action == 'snapshot_write_probe' then
        if not snapshotWrites().validateJob(job) then fail('invalid_job') end
        return
    end
    if job.action == 'mask_snapshot' or maskWrite(job.action) then
        local valid, code = masks().validateJob(job, true)
        if not valid then fail(code) end
        return
    end
    if job.mask ~= nil then fail('invalid_job') end
    if job.action ~= 'work_apply' and job.workflow ~= nil then fail('invalid_job') end
    if job.action == 'sidecar_snapshot' or job.action == 'work_snapshot' or job.action == 'work_apply'
        or job.action == 'snapshot_probe' then
        local keys = {protocol=true, instance_id=true, server_epoch=true, request_id=true, action=true, path=true}
        if job.action ~= 'sidecar_snapshot' then keys.target = true end
        if job.action == 'work_apply' then
            keys.expected_token, keys.params, keys.workflow = true, true, true
            validateWorkflow(job.workflow)
            if job.workflow.mode ~= 'continue' then
                -- Validate the writable intermediate name, including for sealed versions.
                protect({copy_name=workName(job.workflow)})
            end
        end
        for key in pairs(job) do if not keys[key] then fail('invalid_job') end end
    end
end
local function validateTarget(job, baseline)
    local target = job.target
    if type(target) ~= 'table' or target == Json.null or Json.isArray(target) or not text(target.catalog_id) or not text(target.photo_id)
        or not text(target.path) or not sameTarget(target, baseline) or job.path ~= baseline.path then
        fail('target_mismatch')
    end
    for key in pairs(target) do
        if key ~= 'catalog_id' and key ~= 'photo_id' and key ~= 'path' then fail('target_mismatch') end
    end
end
-- First gate only. Never call an undocumented mutator, infer a signature from a
-- string table, create a snapshot, or issue an Apply token from this observation.
function Run:snapshotProbe(job, observationOnly)
    local ref = self:selection(true)
    validateTarget(job, ref)
    if not job.target.catalog_id:match('^/') or not job.target.catalog_id:match('%.lrcat$')
        or job.target.catalog_id:find('/Pictures/Lightroom/', 1, true) then fail('invalid_job') end
    if self:call(method(self.files, 'exists'), ref.path) ~= 'file' then fail('file_unavailable') end
    local function detach(value)
        -- No SDK calls between a getter return and this strict JSON copy. In
        -- particular, never erase an unsupported SDK proxy's metatable via copy().
        local ok, result = self.tasks.pcall(function()
            checkEnvelope({value=value})
            return Json.decode(Json.encode(value))
        end)
        if not ok then fail('result_invalid') end
        return result
    end
    local members, missing, failed = {}, false, false
    local getter, getterPhoto
    for _, name in ipairs(M.snapshotProbeMethods) do
        ref = self:guard(ref, true)
        local ok, value = self.tasks.pcall(function() return ref.photo[name] end)
        self:alive()
        members[name] = ok and type(value) or 'lookup_error'
        if name == 'getDevelopSnapshots' and ok and type(value) == 'function' then
            getter, getterPhoto = value, ref.photo
        end
        missing = missing or members[name] ~= 'function'
        failed = failed or not ok
        ref = self:guard(ref, true)
    end
    -- A2: observation-only members record their type, never fail the probe and
    -- are never called; their type (including lookup_error) is pure evidence.
    for _, name in ipairs(M.snapshotProbeObservations) do
        ref = self:guard(ref, true)
        local ok, value = self.tasks.pcall(function() return ref.photo[name] end)
        self:alive()
        members[name] = ok and type(value) or 'lookup_error'
        ref = self:guard(ref, true)
    end
    local listing = {status='not_callable', return_count=0, types=Json.array(), values=Json.array()}
    if members.getDevelopSnapshots == 'function' then
        local function pack(...) return {n=select('#', ...), ...} end
        local ok, values = self.tasks.pcall(function()
            -- Explicit zero-argument documented candidate; no signature retries.
            -- Use the observed member and receiver: a second __index lookup
            -- could yield after the guard and invoke a getter after cancellation.
            return pack(getter(getterPhoto))
        end)
        if not ok then
            listing.status, failed = 'call_error', true
        else
            if values.n > 8 then fail('result_invalid') end
            listing.status, listing.return_count = 'returned', values.n
            for i = 1, values.n do
                local kind = type(values[i])
                if kind ~= 'nil' and kind ~= 'boolean' and kind ~= 'number'
                    and kind ~= 'string' and kind ~= 'table' then fail('result_invalid') end
                listing.types[i] = kind
                -- Do not confuse false, nil, no return values, or an empty table.
                listing.values[i] = kind == 'nil' and Json.null or detach(values[i])
            end
        end
    end
    ref = self:guard(ref, true)
    local settings = detach(self:invoke(ref.photo, 'getDevelopSettings'))
    if type(settings) ~= 'table' or settings == Json.null or Json.isArray(settings) then
        fail('snapshot_invalid')
    end
    self:guard(ref, true)
    local code = failed and 'snapshot_probe_failed' or missing and 'snapshot_api_unavailable' or 'ok'
    local result = {ok=code == 'ok', code=code, may_have_written=false,
        probe={phase='capability', gate_version=2, target=copy(job.target), members=members, listing=listing,
            settings=settings, mutation_performed=false, content_verified=false}}
    checkEnvelope(envelope(job, result))
    if result.ok and not observationOnly then
        -- A's result and read-only behavior stay unchanged. Registry entries are
        -- private, detached and valid only within this executor's current epoch.
        self.owner.snapshotCapabilities[job.request_id] = {epoch=job.server_epoch,
            target=copy(job.target), result=copy(result)}
    end
    return result
end
local function validateParams(values)
    if type(values) ~= 'table' or values == Json.null or Json.isArray(values) then fail('invalid_params') end
    if Params.mixedWb(values) then fail('invalid_params') end
    local count = 0
    for name, value in pairs(values) do
        count = count + 1
        if count > 64 then fail('invalid_params') end
        local def = Params.byName[name]
        if Params.curvesByName[name] then
            if not Params.validateCurve(value) then fail('invalid_params') end
        elseif Params.modesByName[name] then
            if not Params.validateMode(name, value) then fail('invalid_params') end
        elseif Params.relativeWbByName[name] then
            if not Params.validateRelativeWb(value) then fail('invalid_params') end
        elseif not def or not Params.finite(value) or value < def.min or value > def.max
            or (name == 'PostCropVignetteStyle' and value ~= math.floor(value))
            or math.abs(value / def.step - math.floor(value / def.step + .5)) > .000001 then
            fail('invalid_params')
        end
    end
end
local function plan(values, before)
    validateParams(values)
    local current, goals, writes = Params.current(before.settings), {}, {}
    local changed, wb = false, false
    for name, value in pairs(values) do
        local def = Params.definition(name)
        if def.kind == 'curve' then
            -- Current values need only be readable; strict policy applies to targets.
            if not Params.validateSdkCurve(current[name]) then fail('param_unavailable') end
            goals[def.sdk] = Params.copyCurve(value)
            if not Params.curveEqual(value, current[name])
                or before.settings.ToneCurveName2012 ~= 'Custom'
                or before.settings.EnableToneCurve == false then
                changed, writes[def.sdk] = true, Params.copyCurve(value)
                goals.ToneCurveName2012, writes.ToneCurveName2012 = 'Custom', 'Custom'
                if before.settings.EnableToneCurve == false then
                    goals.EnableToneCurve, writes.EnableToneCurve = true, true
                end
            end
        else
            if not Params.readable(name, current[name]) then fail('param_unavailable') end
            goals[def.sdk] = value
            if not Params.valueEqual(name, value, current[name]) then
                changed, writes[def.sdk] = true, value
                if name == 'Temp' or name == 'Tint' then wb = {'Temp', 'Tint'}
                elseif Params.relativeWbByName[name] then wb = {'IncrementalTemperature', 'IncrementalTint'} end
            end
        end
    end
    if wb then
        -- Numeric WB changes switch to Custom in the SDK; pin BOTH values of
        -- the observed family, never invent or cross absolute/relative units.
        for _, name in ipairs(wb) do
            if not Params.readable(name, current[name]) then fail('param_unavailable') end
            local key = Params.definition(name).sdk
            goals[key] = values[name] or current[name]
            writes[key] = goals[key]
        end
        goals.WhiteBalance = 'Custom'
    end
    return changed, goals, writes
end
function Run:writable(ref)
    local registry = self.owner.immutableCopies[ref.catalog_id]
    if registry and registry[ref.photo_id] then fail('immutable_version') end
    protect(ref)
end
function Run:continueOwned(ref, workflow)
    self:writable(ref)
    local registry = self.owner.workCopies[ref.catalog_id]
    local entry = registry and registry[ref.photo_id]
    if not self:isOwned(ref) or not entry or entry.path ~= ref.path
        or entry.session_id ~= workflow.session_id or entry.candidate_id ~= workflow.candidate_id then
        fail('ownership_lost')
    end
end
function Run:master(ref)
    if ref.photo.catalog ~= nil and ref.photo.catalog ~= ref.catalog then fail('target_mismatch') end
    local photo = ref.photo
    if ref.is_virtual_copy then photo = self:raw(ref.photo, 'masterPhoto') end
    if not object(photo) then fail('sdk_unavailable') end
    local master = self:identity(ref.catalog, photo, ref.catalog_id)
    if master.is_virtual_copy or master.path ~= ref.path
        or (ref.is_virtual_copy and master.photo_id == ref.photo_id)
        or (photo.catalog ~= nil and photo.catalog ~= ref.catalog) then fail('target_mismatch') end
    return master
end
function Run:masterSettings(ref)
    local identity = self:identity(ref.catalog, ref.photo, ref.catalog_id)
    if not sameIdentity(identity, ref) then fail('target_mismatch') end
    local first = self:readPhoto(identity)
    self:sleep()
    identity = self:identity(ref.catalog, ref.photo, ref.catalog_id)
    if not sameIdentity(identity, ref) then fail('snapshot_unstable') end
    local second = self:readPhoto(identity)
    local last = self:identity(ref.catalog, ref.photo, ref.catalog_id)
    if not sameIdentity(last, ref) or not sameState(first, second)
        or self:invoke(ref.catalog, 'getPath') ~= ref.catalog_id then fail('snapshot_unstable') end
    return second.settings
end
function Run:workSnapshot(job)
    -- Only the selected singleton's family is inspected; never a catalog/path search.
    local source = self:selection(true)
    local target = job.target
    validateTarget(job, target or {})
    if target.catalog_id ~= source.catalog_id or target.path ~= source.path then fail('target_mismatch') end
    local master = self:master(source)
    local copies = self:raw(master.photo, 'virtualCopies')
    if type(copies) ~= 'table' then fail('sdk_unavailable') end
    local family, found = {[master.photo_id]=master}, nil
    for _, photo in pairs(copies) do
        local ref = self:identity(source.catalog, photo, source.catalog_id)
        if family[ref.photo_id] then fail('selection_ambiguous') end
        if not ref.is_virtual_copy or ref.path ~= source.path
            or not sameTarget(self:master(ref), master) then fail('target_mismatch') end
        family[ref.photo_id] = ref
    end
    if not family[source.photo_id] or family[source.photo_id].photo ~= source.photo then fail('target_mismatch') end
    found = family[target.photo_id]
    if not found then fail('target_mismatch') end
    if not sameTarget(self:master(found), master) then fail('target_mismatch') end
    self:guard(source, true)
    self:invoke(source.catalog, 'setSelectedPhotos', found.photo, {})
    local snapshot = self:stable(true, found)
    validateTarget(job, snapshot)
    snapshot.profile_observations = Params.profileObservations(snapshot.settings)
    return {ok=true, code='ok', snapshot=self:issue(snapshot, job.server_epoch)}
end
function Run:noteWrite(ref, operation, key)
    if self.evidence then
        if not ref.is_virtual_copy or ref.photo_id == self.evidence.master.photo_id then fail('target_mismatch') end
        local targets = self.evidence.write_targets
        targets[#targets + 1] = {photo_id=ref.photo_id, is_virtual_copy=true, operation=operation, key=key}
    end
end
function Run:isOwned(ref)
    local catalog = self.owner.ownedCopies[ref.catalog_id]
    return ref.is_virtual_copy and catalog and catalog[ref.photo_id] == ref.path
end
function Run:remember(ref)
    local catalogs = self.owner.ownedCopies
    catalogs[ref.catalog_id] = catalogs[ref.catalog_id] or {}
    catalogs[ref.catalog_id][ref.photo_id] = ref.path
    -- Only an ordinary D3 clone establishes timing eligibility. D5/D6 copies
    -- remain owned for their original workflows, but gain no timing capability.
    if self.jobAction == 'apply' then
        local epochs = self.owner.ownedCopyEpochs
        epochs[ref.catalog_id] = epochs[ref.catalog_id] or {}
        epochs[ref.catalog_id][ref.photo_id] = self.jobEpoch
    end
end
function Run:timingOwned(ref)
    self:writable(ref)
    local work = self.owner.workCopies[ref.catalog_id]
    local epochs = self.owner.ownedCopyEpochs and self.owner.ownedCopyEpochs[ref.catalog_id]
    -- This guard also runs inside unmodified B1.execute. Lost D3 ownership is
    -- an original worker error, never a timing-only code in a B1 receipt.
    if ref.is_virtual_copy ~= true or not self:isOwned(ref)
        or not epochs or epochs[ref.photo_id] ~= self.jobEpoch
        or (work and work[ref.photo_id]) then fail('ownership_lost') end
end
function Run:existingCopies(ref)
    local master = ref.photo
    if ref.is_virtual_copy then
        master = self:raw(ref.photo, 'masterPhoto')
        if not object(master) then fail('sdk_unavailable') end
    end
    local copies = self:raw(master, 'virtualCopies')
    if type(copies) ~= 'table' then fail('sdk_unavailable') end
    local ids = {[ref.photo_id]=true, [self:id(master)]=true}
    for _, photo in pairs(copies) do ids[self:id(photo)] = true end
    for id in pairs(self.owner.ownedCopies[ref.catalog_id] or {}) do ids[id] = true end
    return ids
end
function Run:controllerCopyPolicy(ref, writes, owned)
    if owned or next(writes) == nil then return end
    -- Known new-RAW-copy first writes can be overwritten by host initialization.
    -- No verified controller readiness/identity barrier is available to this path.
    -- Refuse BEFORE backup, selection, creation or setters; do not sleep/retry or
    -- automatically split the operation into two requests. Ownership is NOT ready.
    local format = self:raw(ref.photo, 'fileFormat')
    self:guard(ref, true, nil, not self.cloneSource)
    self:unexpired()
    local extension = ref.path:lower():match('%.([^./]+)$')
    if format == 'RAW' or format == 'DNG'
        or extension == 'nef' or extension == 'cr3' or extension == 'dng' then
        fail('raw_vc_controller_write_blocked')
    end
    -- Unknown/unreadable formats cannot silently become a safe RGB exception.
    if type(format) ~= 'string' or not ({JPG=true, JPEG=true, TIFF=true, PSD=true,
        PNG=true, HEIC=true, AVIF=true})[format] then fail('snapshot_invalid') end
end
function Run:preflight(ref, owned)
    if self.wbProbe then
        self.view = self:sdk('LrApplicationView')
        method(self.view, 'getCurrentModuleName'); method(self.view, 'switchToModule')
        method(ref.photo, 'applyDevelopSettings'); method(ref.catalog, 'withWriteAccessDo')
    else
        self.view, self.controller = self:sdk('LrApplicationView'), self:sdk('LrDevelopController')
        method(self.view, 'getCurrentModuleName'); method(self.view, 'switchToModule')
        method(self.controller, 'getValue'); method(self.controller, 'setValue')
    end
    if not owned then
        method(ref.catalog, 'setSelectedPhotos'); method(ref.catalog, 'createVirtualCopies')
        self:existingCopies(ref)
    end
end
function Run:prepare(job, before)
    self:unexpired()
    if type(self.ctx.prepare) ~= 'function' then fail('backup_failed') end
    -- No SDK handles and no references into the private baseline escape to transport.
    local ok, ack = self.tasks.pcall(function()
        return self:call(self.ctx.prepare, copy(job), copy(before))
    end)
    self:alive()
    self:unexpired()
    if not ok or type(ack) ~= 'table' or ack.ok ~= true or not text(ack.backup_path) then fail('backup_failed') end
    return ack.backup_path
end
function Run:observeWb(stage, ref)
    if self.wbProbe and self.wbProbe.observe then
        self:call(self.wbProbe.observe, stage, ref.photo, self.masterRef.photo, self.wbInvocation)
    end
end
function Run:workingCopy(job, before, source)
    self:guard(source, true, nil, not self.cloneSource)
    self:invoke(source.catalog, 'setSelectedPhotos', source.photo, {})
    self:guard(source, true, nil, not self.cloneSource)
    -- Refresh after transport: another task may have created a copy during backup.
    local existing = self:existingCopies(source)
    self:unchanged(before, source, self.cloneSource)
    self:unexpired()
    self:guard(source, true, nil, not self.cloneSource)
    -- Engineering policy: call createVirtualCopies from this async task outside an
    -- outer write gate. Do not assume an undocumented internal transaction or lock.
    -- Even an exception may leave a copy in the catalog, so mark BEFORE the call.
    self.mayHaveWritten = true
    local name = job.workflow and workName(job.workflow) or 'Palantir Work ' .. job.request_id
    local copies = self:invoke(source.catalog, 'createVirtualCopies', name)
    local photo = singleton(copies)
    if not photo then fail('virtual_copy_failed') end
    local ref = self:identity(source.catalog, photo, source.catalog_id)
    if not ref.is_virtual_copy or ref.path ~= source.path or existing[ref.photo_id] then fail('virtual_copy_failed') end
    local after, added = self:existingCopies(source), 0
    for id in pairs(after) do if not existing[id] then added = added + 1 end end
    if added ~= 1 or not after[ref.photo_id] then fail('virtual_copy_failed') end
    for id in pairs(existing) do if not after[id] then fail('virtual_copy_failed') end end
    ref.selected_ids = {[ref.photo_id]=true}
    protect(ref)
    -- Some SDK versions select the newly created copy; no other transition is allowed.
    local selected = self:selection(true)
    if not sameIdentity(selected, source) and not sameIdentity(selected, ref) then fail('target_mismatch') end
    local sourceNow = self:identity(source.catalog, source.photo, source.catalog_id)
    if not self.cloneSource then self:writable(sourceNow) end
    if not sameIdentity(sourceNow, source) or not sameState(before, self:readPhoto(sourceNow)) then
        fail('stale_snapshot')
    end
    selected = self:selection(true)
    if not sameIdentity(selected, source) and not sameIdentity(selected, ref) then fail('target_mismatch') end
    self:observeWb('before_select', ref)
    if self.wbProbe then
        selected = self:selection(true)
        if not sameIdentity(selected, source) and not sameIdentity(selected, ref) then fail('target_mismatch') end
    end
    self:invoke(source.catalog, 'setSelectedPhotos', photo, {})
    self:observeWb('after_select', ref)
    self:guard(ref, true, nil, true)
    local actual, working = self:stable(true, ref)
    if not equal(actual.settings, before.settings) then fail('stale_snapshot') end
    if job.workflow and (actual.copy_name ~= name
        or not sameTarget(self:master(working), self.masterRef)) then fail('virtual_copy_failed') end
    if self.wbProbe and not sameTarget(self:master(working), self.masterRef) then fail('target_mismatch') end
    self:remember(working)
    if job.workflow then
        local registry = self.owner.workCopies
        registry[working.catalog_id] = registry[working.catalog_id] or {}
        registry[working.catalog_id][working.photo_id] = {path=working.path,
            session_id=job.workflow.session_id, candidate_id=job.workflow.candidate_id}
    end
    return actual, working
end
function Run:module(ref)
    self:guard(ref, true, nil, true)
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then
        self:guard(ref, true, nil, true)
        self:call(method(self.view, 'switchToModule'), 'develop')
        self:guard(ref, true, nil, true)
    end
    for i = 0, MODULE_POLLS do
        self:guard(ref, true, nil, true)
        if self:call(method(self.view, 'getCurrentModuleName')) == 'develop' then
            self:guard(ref, true, nil, true)
            return
        end
        if i < MODULE_POLLS then self:sleep(); self:guard(ref, true, nil, true) end
    end
    fail('module_not_ready')
end
function Run:writeGuard(ref)
    self:unexpired()
    if self.source and not sameTarget(self.source, ref) then
        local source = self:identity(self.source.catalog, self.source.photo, self.source.catalog_id)
        if not self.cloneSource then self:writable(source) end
        if not sameIdentity(source, self.source) then fail('target_mismatch') end
    end
    self:guard(ref, true, nil, true)
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
    self:assertSelection(ref, true)
    self:alive()
    if self.timingSession then self:timingOwned(ref) end -- pure; no new SDK guard window
end
function Run:seal(job, actual, working)
    local setter = method(working.photo, 'setRawMetadata')
    local name, sealed = workName(job.workflow, true), false
    self:invoke(working.catalog, 'withWriteAccessDo', 'Palantir seal version', function()
        self:unchanged(actual, working)
        self:writeGuard(working)
        -- Fail closed even if the SDK changes the name and then throws/yields cancellation.
        local registry = self.owner.immutableCopies
        registry[working.catalog_id] = registry[working.catalog_id] or {}
        registry[working.catalog_id][working.photo_id] = working.path
        self:noteWrite(working, 'setRawMetadata', 'copyName')
        self.mayHaveWritten = true
        self:call(setter, working.photo, 'copyName', name)
        sealed = true
    end)
    if not sealed then fail('sdk_error') end
    working.copy_name = name
    local after = self:stable(true, working)
    if not equal(after.settings, actual.settings) then fail('readback_mismatch') end
    return after
end
-- One photo-addressed WB patch. No controller fallback, sleep or setter retry.
-- SDK 14.3: optional arguments are history name / flatten-auto, NOT plugin.
function Run:writeWbPhoto(before, working, writes)
    local setter = method(working.photo, 'applyDevelopSettings')
    local patch = {Temperature=writes.Temperature, Tint=writes.Tint, WhiteBalance='Custom'}
    if not Params.finite(patch.Temperature) or not Params.finite(patch.Tint)
        or not working.is_virtual_copy or not self:isOwned(working) then fail('invalid_params') end
    self:observeWb('before_photo_write', working)
    local open, invoked = true, false
    self.wbInvocation = {attempted=false, returned=false}
    local ok, status = self.tasks.pcall(function()
        return self:invoke(working.catalog, 'withWriteAccessDo', 'Palantir D30 WB probe', function()
            -- Even a broken SDK returning queued must not mutate after this run ends.
            if not open then return end
            if invoked then fail('sdk_error') end
            invoked = true
            self:writeGuard(working)
            local latest = self:readPhoto(working)
            if not sameState(before, latest) then fail('stale_snapshot') end
            -- The full reader may yield: recheck selection/protection and TTL,
            -- then a final detached settings witness. This finite tail is NOT CAS;
            -- edits inside its last getter/clock remain an SDK observation limit.
            self:writeGuard(working)
            local settings = copy(self:invoke(working.photo, 'getDevelopSettings'))
            if not equal(before.settings, settings) then fail('stale_snapshot') end
            self:unexpired()
            if not open then return end -- also stop an already-started queued callback
            for _, key in ipairs({'Temperature', 'Tint', 'WhiteBalance'}) do
                self:noteWrite(working, 'applyDevelopSettings', key)
            end
            self.mayHaveWritten = true
            self.wbInvocation.attempted = true
            local function returned(...)
                local kinds, values = Json.array(), Json.array()
                for i = 1, select('#', ...) do
                    local value = select(i, ...)
                    kinds[i] = type(value)
                    values[i] = value == nil and Json.null or copy(value)
                end
                self.wbInvocation.return_count = select('#', ...)
                self.wbInvocation.types, self.wbInvocation.values = kinds, values
                self.wbInvocation.returned = true
            end
            returned(setter(working.photo, patch))
            self:alive()
        end, {timeout=0, asynchronous=false})
    end)
    open = false
    self.wbInvocation.transaction_status = ok and status or 'error'
    if not ok then
        -- Local authorized probe evidence only; never added to a bridge response/log.
        self.wbInvocation.error_type, self.wbInvocation.error = type(status), tostring(status)
    end
    -- Observation is outside the completed/failed transaction, including failures.
    if not ok then
        self.tasks.pcall(function() self:observeWb('photo_write_failed', working) end)
        error(status, 0) -- Never replace the original failure with a logging error.
    end
    self:observeWb('after_photo_write', working)
    if status ~= 'executed' or not invoked then fail('sdk_error') end
    -- Only now can the catalog transaction have committed; no in-gate readback.
    self:writeGuard(working)
end
-- One photo-addressed curve patch, containing only requested channels + Custom.
-- No controller curve setter, retries, or fallback after an uncertain SDK result.
function Run:writeCurves(before, working, writes)
    local setter = method(working.photo, 'applyDevelopSettings')
    local patch = {ToneCurveName2012='Custom'}
    if writes.EnableToneCurve ~= nil then patch.EnableToneCurve = writes.EnableToneCurve end
    for _, def in ipairs(Params.curves) do
        if writes[def.sdk] ~= nil then patch[def.sdk] = Params.plainCurve(writes[def.sdk]) end
    end
    local open, invoked, attempted = true, false, false
    local ok, status = self.tasks.pcall(function()
        return self:invoke(working.catalog, 'withWriteAccessDo', 'Palantir curves', function()
            if not open then return end
            if invoked then fail('sdk_error') end
            invoked = true
            self:unchanged(before, working)
            self:writeGuard(working)
            local latest = copy(self:invoke(working.photo, 'getDevelopSettings'))
            if not equal(before.settings, latest) then fail('stale_snapshot') end
            self:unexpired()
            if not open then return end
            for key in pairs(patch) do self:noteWrite(working, 'applyDevelopSettings', key) end
            self.curveBefore = copy(before.settings)
            self.mayHaveWritten, attempted = true, true
            self:call(setter, working.photo, patch)
        end, {timeout=0, asynchronous=false})
    end)
    open = false
    if not ok then error(status, 0) end
    if status ~= 'executed' or not attempted then fail('sdk_error') end
    self:writeGuard(working)
end
function Run:apply(job, baseline)
    validateTarget(job, baseline.snapshot)
    self.issuedAt = baseline.issuedAt
    self:unexpired()
    local before, source = self:stable(true)
    if not sameTarget(before, baseline.snapshot) then fail('target_mismatch') end
    if not sameState(before, baseline.snapshot) then fail('stale_snapshot') end
    before.expected_token = job.expected_token -- Backup server compares the original full baseline.
    if baseline.snapshot.profile_observations ~= nil then
        before.profile_observations = Params.profileObservations(before.settings)
    end
    if self.timingSession then self:timingOwned(source) end -- never auto-create a VC
    local workflow = job.workflow
    self.cloneSource = workflow ~= nil and workflow.mode ~= 'continue'
    if workflow and workflow.mode == 'continue' then self:continueOwned(source, workflow)
    elseif not self.cloneSource then self:writable(before) end
    local changed, goals, writes = plan(job.params, before)
    if not changed and not self.cloneSource then
        self:unexpired()
        return {ok=true, code='ok', changed=false, snapshot=self:issue(before, job.server_epoch)}
    end
    local owned = not self.cloneSource and self:isOwned(source)
    if not self.wbProbe then self:controllerCopyPolicy(source, writes, owned) end
    self:preflight(source, owned)
    if writes.ToneCurveName2012 then
        method(source.photo, 'applyDevelopSettings'); method(source.catalog, 'withWriteAccessDo')
    end
    if workflow or self.wbProbe then
        self.masterRef = self:master(source)
        self.evidence = {master={catalog_id=self.masterRef.catalog_id, photo_id=self.masterRef.photo_id,
            path=self.masterRef.path, before=self:masterSettings(self.masterRef)}, write_targets=Json.array()}
        if workflow and workflow.mode == 'version' then method(source.catalog, 'withWriteAccessDo') end
        -- Real master, not a proxy based on the selected virtual copy. Before
        -- prepare, selection/module changes, createVirtualCopies or any setter.
        if workflow then workBudget(job, before, self.evidence.master.before, writes, goals) end
        if self.wbProbe then self.wbMasterBefore = self:readPhoto(self.masterRef) end
    end
    self:unchanged(before, source, self.cloneSource)
    local backupPath = self:prepare(job, before)
    before, source = self:unchanged(before, source, self.cloneSource)
    self.source = source
    local workingBefore, working = before, source
    if not owned then workingBefore, working = self:workingCopy(job, before, source) end
    self:module(working)
    self:unchanged(workingBefore, working)
    if self.wbProbe then
        self:writeWbPhoto(workingBefore, working, writes)
    else
    -- Fail an unreadable planned field before the first parameter write, not halfway through.
    for _, def in ipairs(controllerParams) do
        if writes[def.sdk] ~= nil then
            self:writeGuard(working)
            local current = self:call(method(self.controller, 'getValue'), def.sdk)
            self:writeGuard(working)
            if not Params.readable(def.name, current) then fail('param_unavailable') end
            if current ~= workingBefore.settings[def.sdk] then fail('stale_snapshot') end
        end
    end
    self:unchanged(workingBefore, working)
    if writes.ToneCurveName2012 then self:writeCurves(workingBefore, working, writes) end
    local wroteWB = false
    -- Keep the locally verified Exposure2012/Highlights2012 keys and Temp ->
    -- Temperature mapping. Any legacy-document alias questions need real-LR checks.
    for _, def in ipairs(controllerParams) do
        local value = writes[def.sdk]
        if value ~= nil then
            self:writeGuard(working)
            local current = self:call(method(self.controller, 'getValue'), def.sdk)
            if not Params.readable(def.name, current) then fail('param_unavailable') end
            local wb = def.name == 'Temp' or def.name == 'Tint' or Params.relativeWbByName[def.name] ~= nil
            -- A previous WB write may recalculate its companion; pin that one deliberately.
            if not (wb and wroteWB) and current ~= workingBefore.settings[def.sdk] then fail('stale_snapshot') end
            self:writeGuard(working)
            -- The guard above can yield: the earlier comparison is now only a probe.
            -- Re-read AFTER its final selection check; no metadata/module/selection
            -- SDK calls may be inserted between this last comparison and setValue.
            -- This is a bounded optimistic check, NOT CAS or a selection lock:
            -- getValue/setValue themselves may yield or race external UI/SDK edits.
            -- A selection change inside either SDK call can still redirect a write;
            -- later guards can detect it, not undo it. Unobserved ABA, revision-only
            -- or unrelated-setting changes after the full snapshot also remain possible.
            local setValue = method(self.controller, 'setValue')
            local latest = self:call(method(self.controller, 'getValue'), def.sdk)
            if not Params.readable(def.name, latest) then fail('param_unavailable') end
            if latest ~= current then fail('stale_snapshot') end
            self:noteWrite(working, 'setValue', def.sdk) -- Pure bookkeeping; no SDK yield here.
            self.mayHaveWritten = true
            self:call(setValue, def.sdk, value)
            if wb then wroteWB = true end
            self:writeGuard(working)
        end
    end
    end -- Ordinary controller path is unchanged; D30 probe never enters it.
    -- Private timing hook is AFTER every setter and its trailing guard, never
    -- between the final getValue/setValue pair and never inside an added gate.
    if self.afterSetters then self.afterSetters() end
    local actual = self:converged(working, goals)
    if workflow and workflow.mode == 'replay' and not equal(actual.settings, baseline.snapshot.settings) then
        fail('readback_mismatch')
    end
    if workflow and workflow.mode == 'version' then
        actual = self:seal(job, actual, working)
    end
    if self.evidence then
        if not sameTarget(self:master(working), self.masterRef) then fail('target_mismatch') end
        self.evidence.master.after = self:masterSettings(self.masterRef)
        if not equal(self.evidence.master.before, self.evidence.master.after) then fail('master_changed') end
        if self.wbProbe and not sameState(self.wbMasterBefore, self:readPhoto(self.masterRef)) then
            fail('master_changed')
        end
        self:guard(working, true, nil, not workflow or workflow.mode ~= 'version')
        self:unexpired()
    end
    actual = self:readbackFinalize(job, actual, working)
    return {ok=true, code='ok', snapshot=actual,
        source={catalog_id=source.catalog_id, photo_id=source.photo_id, path=source.path},
        sdk_verified=true, history_verified=false, preview_verified=false, changed=true,
        backup_path=backupPath, evidence=self.evidence}
end

-- D6 deliberately does not reuse global-controller preflight or module switching.
function Run:maskCapabilities(ref)
    local version = 'unknown'
    if type(self.application.versionString) == 'function' then
        local value = self:call(self.application.versionString)
        if text(value) and #value <= 256 then version = value end
    end
    if type(import) == 'function' then
        local ok, controller = pcall(import, 'LrDevelopController') -- Non-yielding namespace lookup only.
        if not ok then fail('sdk_error') end -- Import failures are not proof of unsupported APIs.
        if object(controller) then self.controller = controller end
    end
    self:alive()
    self.maskCapabilitiesValue = masks().capabilities(version,
        self.controller ~= nil and type(self.controller.createNewMask) == 'function',
        type(ref.photo.getDevelopSettings) == 'function')
    return self.maskCapabilitiesValue
end
function Run:maskTime()
    -- Always sample AFTER yielding guards; never carry an age across another SDK call.
    local now = self:now()
    if self.issuedAt and (now < self.issuedAt or now >= self.issuedAt + TTL) then fail('token_expired') end
    if self.maskLastTime and now < self.maskLastTime then fail('token_expired') end
    self.maskLastTime = now
    if self.maskDeadline and now >= self.maskDeadline then fail('mask_geometry_pending') end
    return now
end
function Run:maskGuard(ref)
    self:writeGuard(ref)
    if not self:isOwned(ref) then fail('ownership_lost') end
    -- Recheck module after the selection guard, whose metadata calls may yield.
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
    self:guard(ref, true, nil, true)
    self:unexpired()
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
    self:assertSelection(ref, true)
    self:alive()
    return self:maskTime() -- Last yielding guard operation, including TTL/deadline checks.
end
function Run:maskMasterEvidence(ref)
    self:maskGuard(ref)
    if not sameTarget(self:master(ref), self.masterRef) then fail('target_mismatch') end
    self.evidence.master.after = self:masterSettings(self.masterRef)
    if not equal(self.evidence.master.before, self.evidence.master.after) then fail('master_changed') end
    self:maskGuard(ref)
end
function Run:maskPollSample(ref, observe)
    -- Unlike readPhoto, expose only a weak-revision race as a transient flag.
    -- Inspect EVERY detached settings sample before reading the trailing revision:
    -- a concurrent old-group/global edit must never be hidden by a revision retry.
    local revision = self:revision(ref.photo)
    local settings = self:invoke(ref.photo, 'getDevelopSettings')
    if type(settings) ~= 'table' then fail('snapshot_invalid') end
    settings = copy(settings)
    local snapshot = {catalog_id=ref.catalog_id, photo_id=ref.photo_id, path=ref.path,
        is_virtual_copy=ref.is_virtual_copy, copy_name=ref.copy_name, settings=settings,
        params=Params.current(settings), instance_id=self.ctx.instanceId}
    observe(snapshot) -- Pure validation; never catches selection/SDK/cancellation errors.
    local after = self:revision(ref.photo)
    snapshot.lastEditTime, snapshot.editCount = after.lastEditTime, after.editCount
    return snapshot, equal(revision, after)
end
function Run:maskFinalize(job, expected, ref, readonly)
    local function guard()
        if readonly then self:guard(ref, false, 'snapshot_unstable')
        else self:maskGuard(ref) end
    end
    local function matches(actual)
        if not sameIdentity(expected, actual) or expected.lastEditTime ~= actual.lastEditTime
            or expected.editCount ~= actual.editCount then fail('snapshot_unstable') end
        if readonly then
            if not equal(expected.settings, actual.settings) then fail('snapshot_unstable') end
        elseif not masks().sameSettings(expected.settings, actual.settings, equal) then
            fail('mask_readback_mismatch')
        end
    end
    -- Fixed-length closing sequence, NOT guard/read recursion. The issuance clock
    -- used to be sampled after validation; it can yield, so take it before the
    -- closing guard + revision/settings witness. Its earlier time is conservative.
    guard()
    local checked = self:readPhoto(ref)
    matches(checked)
    guard()
    local issuedAt = self:maskTime()
    guard()
    local revision = self:revision(ref.photo)
    if revision.lastEditTime ~= checked.lastEditTime or revision.editCount ~= checked.editCount then
        fail('snapshot_unstable')
    end
    -- FINAL SDK READ. No clock, guard, metadata, logging, or other SDK calls below.
    -- Detects settings changes made during all preceding guards/revision/clock calls.
    -- A mutation inside this final getter after it captured its return value, or an
    -- unobserved ABA, is the unavoidable non-CAS observation boundary, not a lock.
    local finalSettings = self:invoke(ref.photo, 'getDevelopSettings')
    if type(finalSettings) ~= 'table' then fail('snapshot_invalid') end
    checked.settings = copy(finalSettings)
    checked.params = Params.current(checked.settings)
    if readonly then checked.profile_observations = Params.profileObservations(checked.settings) end
    matches(checked)
    self:alive() -- ctx.alive is explicitly non-yielding.
    self.owner.counter = self.owner.counter + 1
    checked.expected_token = self.ctx.instanceId .. ':' .. self.owner.sequence .. ':' .. self.owner.counter
    self.owner.latest = {snapshot=copy(checked), token=checked.expected_token, epoch=job.server_epoch, issuedAt=issuedAt}
    return checked
end
function Run:maskSnapshot(job)
    local ref = self:selection(false)
    local capabilities = self:maskCapabilities(ref)
    if type(ref.photo.getDevelopSettings) ~= 'function' then fail('mask_unsupported') end
    local snapshot, current = self:stable(false, ref)
    if snapshot.path ~= job.path then fail('target_mismatch') end
    snapshot = self:maskFinalize(job, snapshot, current, true)
    return {ok=true, code='ok', snapshot=snapshot,
        capabilities=capabilities, masks=masks().summary(snapshot.settings)}
end
local function maskBudget(job, before, masterSettings, actualSettings)
    -- D5 envelope shape, worst-case escaped metadata and numeric expansion slack.
    -- Unknown future AI geometry cannot be predicted: reserve and check again before
    -- attachment, then bound the final envelope (including SDK growth) after writing.
    local unknown, number = string.rep('\0', 4096), -1.7976931348623157e308
    local settings = copy(actualSettings or before.settings)
    local groups = settings.MaskGroupBasedCorrections
    if not groups then groups = Json.array(); settings.MaskGroupBasedCorrections = groups end
    local group
    if job.action == 'mask_create' and not actualSettings then
        group = {CorrectionSyncID=unknown, CorrectionName=unknown}
        groups[#groups + 1] = group
    else
        for _, value in ipairs(groups) do
            if value.CorrectionSyncID == job.mask.correction_id then group = value end
        end
    end
    if group then
        for key, value in pairs(job.params) do group[key] = value end
        if job.mask.name then group.CorrectionName = job.mask.name end
    end
    local params, targets = Params.current(settings), Json.array()
    for _, def in ipairs(Params.list) do params[def.name] = number end
    if job.action == 'mask_create' then
        targets[#targets + 1] = {photo_id=unknown, is_virtual_copy=true, operation='createNewMask', key=job.mask.type}
    end
    targets[#targets + 1] = {photo_id=unknown, is_virtual_copy=true, operation='applyDevelopSettings', key='MaskGroupBasedCorrections'}
    local snapshot = {catalog_id=before.catalog_id, path=before.path, photo_id=unknown,
        is_virtual_copy=true, copy_name=unknown, settings=settings, params=params,
        instance_id=before.instance_id, expected_token=unknown, lastEditTime=number, editCount=number}
    local payload = envelope(job, {ok=true, code='ok', changed=true, snapshot=snapshot,
        source={catalog_id=before.catalog_id, photo_id=before.photo_id, path=before.path},
        sdk_verified=true, history_verified=false, preview_verified=false, backup_path=unknown,
        evidence={master={catalog_id=before.catalog_id, photo_id=unknown, path=before.path,
            before=masterSettings, after=masterSettings}, write_targets=targets},
        mask={correction_id=unknown, type=job.mask.type or 'existing', creation='not_requested',
            adjustment='verified', geometry_ready=true, panel_verified=false, coverage_verified=false}})
    payload.server_epoch, payload.request_id = unknown, string.rep('x', 256)
    checkEnvelope(payload, 3 * WORK_SETTINGS_RESERVE)
end
function Run:maskApply(job, baseline)
    local native = masks()
    self.maskProgress = native.progress(job)
    self.issuedAt = baseline.issuedAt
    self:unexpired()
    if job.path ~= baseline.snapshot.path then fail('target_mismatch') end
    local ref = self:selection(true)
    local capabilities = self:maskCapabilities(ref)
    if type(ref.photo.getDevelopSettings) ~= 'function' then fail('mask_unsupported') end
    local before, source = self:stable(true, ref)
    if not sameTarget(before, baseline.snapshot) then fail('target_mismatch') end
    if not sameState(before, baseline.snapshot) then fail('stale_snapshot') end
    before.expected_token = job.expected_token
    if baseline.snapshot.profile_observations ~= nil then
        before.profile_observations = Params.profileObservations(before.settings)
    end
    self:writable(source)
    local owned = self:isOwned(source)
    if job.action == 'mask_update' and not owned then fail('ownership_lost') end
    native.preflight(before.settings, job, fail)
    if job.action == 'mask_create' and not capabilities.api_present then fail('mask_unsupported') end
    if type(source.photo.applyDevelopSettings) ~= 'function' then fail('mask_unsupported') end
    method(source.catalog, 'withWriteAccessDo')
    self.view = self:sdk('LrApplicationView')
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
    if not owned then
        protect({copy_name='Palantir Work ' .. job.request_id})
        method(source.catalog, 'setSelectedPhotos'); method(source.catalog, 'createVirtualCopies')
        self:existingCopies(source)
    end
    self.masterRef = self:master(source)
    self.evidence = {master={catalog_id=self.masterRef.catalog_id, photo_id=self.masterRef.photo_id,
        path=self.masterRef.path, before=self:masterSettings(self.masterRef)}, write_targets=Json.array()}
    maskBudget(job, before, self.evidence.master.before)
    self:unchanged(before, source)
    self.backupPath = self:prepare(job, before)
    before, source = self:unchanged(before, source)
    self.source = source
    if self:call(method(self.view, 'getCurrentModuleName')) ~= 'develop' then fail('module_not_ready') end
    local workingBefore, working = before, source
    if not owned then workingBefore, working = self:workingCopy(job, before, source) end
    if not sameTarget(self:master(working), self.masterRef) then fail('target_mismatch') end
    self:maskGuard(working)
    self:unchanged(workingBefore, working)
    local actual, mask = native.apply(self, job, workingBefore, working, {fail=fail, equal=equal,
        bound=function(snapshot) checkEnvelope(envelope(job, {snapshot=snapshot})) end,
        budget=function(settings) maskBudget(job, before, self.evidence.master.before, settings) end})
    actual = self:maskFinalize(job, actual, working)
    return {ok=true, code='ok', changed=true, snapshot=actual,
        source={catalog_id=source.catalog_id, photo_id=source.photo_id, path=source.path},
        sdk_verified=true, history_verified=false, preview_verified=false, backup_path=self.backupPath,
        evidence=self.evidence, mask=mask}
end

local Executor = {}
Executor.__index = Executor
local function resultError(code, written, mismatches)
    return {ok=false, code=code, may_have_written=written == true, readback_mismatches=mismatches}
end
function Executor:execute(job, ticket)
    local action = type(job) == 'table' and job.action or nil
    local session = timingSessions[self]
    local internal = session and ticket ~= nil and ticket == session.ticket
    if self.busy and not internal then return resultError('busy', false) end
    if action == 'snapshot_timing_probe' and not internal then
        return resultError('snapshot_timing_probe_disabled', false)
    end
    self.busy = true
    local tasks = importSDK('LrTasks')
    if not tasks or type(tasks.pcall) ~= 'function' then
        if not internal then self.busy = false end
        return resultError('sdk_unavailable', false)
    end
    local run = setmetatable({owner=self, ctx=self.ctx, tasks=tasks, mayHaveWritten=false,
        jobEpoch=type(job) == 'table' and job.server_epoch, jobAction=action,
        timingSession=internal and session or nil,
        afterSetters=internal and session.phase == 'apply' and session.hook or nil,
        wbProbe=wbProbes[self]}, Run)
    local ok, result = tasks.pcall(function()
        if not text(self.ctx.instanceId) or type(self.ctx.alive) ~= 'function' then fail('invalid_context') end
        run:alive()
        local prior = type(job) == 'table' and self.snapshotSeen[job.request_id]
        if prior then
            run.mayHaveWritten = not observation(action) and prior.may_have_written
            local encoded, fingerprint = tasks.pcall(Json.encode, job)
            if not encoded or fingerprint ~= prior.fingerprint then fail('invalid_job') end
            return resultError('duplicate_request', run.mayHaveWritten)
        end
        if not internal and type(job) == 'table' and self.timingIds[job.request_id] then
            run.mayHaveWritten = not observation(action)
            fail('duplicate_request')
        end
        if internal and session.cancelled then fail('cancelled') end
        if internal and session.phase == 'preflight' then
            if not timing().validateJob(job) then fail('invalid_job') end
        else validateJob(job, self.ctx) end
        if run.wbProbe then
            local probe = run.wbProbe
            if probe.used then
                run.mayHaveWritten = probe.written
                fail('duplicate_request')
            end
            if job.path ~= probe.scope.path or (job.action ~= 'snapshot' and job.action ~= 'apply') then
                fail('invalid_job')
            end
            if job.action == 'apply' then
                if type(job.target) ~= 'table' or job.request_id ~= probe.scope.request_id
                    or not sameTarget(job.target, probe.scope) then
                    fail('target_mismatch')
                end
                if type(job.params) ~= 'table' or next(job.params) == nil then fail('invalid_params') end
                for key in pairs(job.params) do
                    if key ~= 'Temp' and key ~= 'Tint' then fail('invalid_params') end
                end
                probe.used = true -- one attempt, even if token/backup/SDK later fails
            end
        end
        if self.snapshotEpoch ~= job.server_epoch then
            self.snapshotEpoch = job.server_epoch
            self.snapshotCapabilities, self.snapshotOrigins = {}, {}
        end
        if job.action == 'snapshot_probe' and not internal then self.snapshotCapabilities[job.request_id] = nil end
        if job.action == 'snapshot_write_probe' then
            if self.snapshotSeenCount >= 2048 then fail('replay_limit') end
            local encoded, fingerprint = tasks.pcall(function()
                checkEnvelope(job)
                return Json.encode(job)
            end)
            if not encoded then fail('invalid_job') end
            self.snapshotSeenCount = self.snapshotSeenCount + 1
            self.snapshotSeen[job.request_id] = {fingerprint=fingerprint, may_have_written=false}
            run.snapshotSeenEntry = self.snapshotSeen[job.request_id]
            job = Json.decode(fingerprint) -- Strict detachment before the first SDK yield.
            self.latest = nil
        end
        if maskWrite(job.action) then
            local seen = self.maskSeen[job.request_id]
            if seen then
                run.mayHaveWritten = seen.may_have_written
                if not equal(seen.job, job) then fail('invalid_job') end
                return resultError('duplicate_request', seen.may_have_written)
            end
            if self.maskSeenCount >= 2048 then fail('replay_limit') end
        end
        -- Consume and detach without any yield. A failed operation is never replayed.
        local baseline = self.latest
        if job.action == 'snapshot' or job.action == 'work_snapshot' or job.action == 'mask_snapshot'
            or job.action == 'snapshot_probe' then
            self.latest = nil
        elseif maskWrite(job.action) then
            if not baseline or job.expected_token ~= baseline.token or job.server_epoch ~= baseline.epoch then
                fail('stale_token')
            end
            self.latest = nil
            if not masks().validateParams(job.params) then fail('invalid_params') end
            self.maskSeen[job.request_id] = {job=copy(job), may_have_written=false}
            self.maskSeenCount = self.maskSeenCount + 1
            run.maskSeenEntry = self.maskSeen[job.request_id]
        elseif require('LrOps').isAction(job.action) then
            if require('LrOps').needsToken(job.action) then
                if not baseline or job.expected_token ~= baseline.token or job.server_epoch ~= baseline.epoch then
                    fail('stale_token')
                end
                self.latest = nil
            end
        elseif job.action == 'apply' or job.action == 'work_apply' then
            if not baseline or job.expected_token ~= baseline.token or job.server_epoch ~= baseline.epoch then
                fail('stale_token')
            end
            self.latest = nil
            validateParams(job.params)
            if job.action == 'work_apply' then
                if (job.workflow.mode == 'continue' and next(job.params) == nil)
                    or (job.workflow.mode == 'replay' and next(job.params) ~= nil) then fail('invalid_params') end
            end
        end
        job = copy(job)
        if run:call(method(tasks, 'canYield')) ~= true then fail('async_required') end
        if job.action == 'live_selection' then
            run.application = run:sdk('LrApplication')
            return run:liveSelection(job)
        end
        method(tasks, 'sleep')
        run.application, run.date, run.files = run:sdk('LrApplication'), run:sdk('LrDate'), run:sdk('LrFileUtils')
        if job.action == 'export_preview' then return run:exportPreview(job) end
        if require('LrOps').isAction(job.action) then
            return require('LrOps').execute(run, job, baseline, {
                fail=fail, method=method, equal=equal, protect=protect, sameState=sameState,
            })
        end
        if run.wbProbe and not sameTarget(run:selection(true), run.wbProbe.scope) then
            fail('target_mismatch')
        end
        if internal and session.phase == 'preflight' then
            return timing().preflight(run, job, {fail=fail, method=method, equal=equal,
                protect=protect, validateTarget=validateTarget, bound=checkEnvelope, envelope=envelope})
        end
        if maskWrite(job.action) then return run:maskApply(job, baseline) end
        if job.action == 'mask_snapshot' then return run:maskSnapshot(job) end
        if job.action == 'apply' or job.action == 'work_apply' then return run:apply(job, baseline) end
        if job.action == 'work_snapshot' then return run:workSnapshot(job) end
        if job.action == 'sidecar_snapshot' then return run:sidecarSnapshot(job) end
        if job.action == 'snapshot_probe' then return run:snapshotProbe(job, internal) end
        if job.action == 'snapshot_write_probe' then
            return snapshotWrites().execute(run, job, {fail=fail, method=method, equal=equal,
                protect=protect, validateTarget=validateTarget, bound=checkEnvelope, envelope=envelope})
        end
        local snapshot = run:stable(false)
        if snapshot.path ~= job.path then fail('target_mismatch') end
        if run.wbProbe and not sameTarget(snapshot, run.wbProbe.scope) then fail('target_mismatch') end
        if job.target ~= nil then validateTarget(job, snapshot) end
        snapshot.profile_observations = Params.profileObservations(snapshot.settings)
        return {ok=true, code='ok', snapshot=run:issue(snapshot, job.server_epoch)}
    end)
    if ok and (run.wbProbe or job.action == 'work_apply' or job.action == 'mask_snapshot' or maskWrite(job.action)) then
        local bounded = tasks.pcall(function() checkEnvelope(envelope(job, result)) end)
        if not bounded then
            -- SDK settings growth is unbounded. Never truncate or strand a result;
            -- discard the issued token and return a small ACKable uncertain outcome.
            self.latest = nil
            result = resultError('result_invalid', run.mayHaveWritten)
        end
    end
    if not ok then
        local code, mismatches = 'sdk_error', nil
        if type(result) == 'table' and result[failureTag] then
            code, mismatches = result.code, result.readback_mismatches
        end
        result = resultError(code, run.mayHaveWritten, mismatches)
        if run.maskProgress then
            result.mask, result.backup_path = copy(run.maskProgress), run.backupPath
        end
        result.capabilities = run.maskCapabilitiesValue
        if maskWrite(action) or action == 'mask_snapshot' then
            local bounded = tasks.pcall(function() checkEnvelope(envelope(job, result)) end)
            if not bounded then result = resultError('result_invalid', run.mayHaveWritten) end
        end
        if type(self.ctx.log) == 'function' then
            tasks.pcall(function() self.ctx.log(code) end) -- Never pass SDK/transport error text.
        end
    end
    if run.wbProbe and run.wbProbe.used then
        run.wbProbe.written = run.wbProbe.written or run.mayHaveWritten
    end
    if run.maskSeenEntry then run.maskSeenEntry.may_have_written = run.mayHaveWritten end
    if run.snapshotSeenEntry then run.snapshotSeenEntry.may_have_written = run.mayHaveWritten end
    if not internal then self.busy = false end
    return result
end
function Executor:executeTiming(job, key, host)
    if key == nil or key ~= timingKeys[self] then return resultError('snapshot_timing_probe_disabled', false) end
    if self.busy then return resultError('busy', false) end
    local tasks = importSDK('LrTasks')
    if not tasks or type(tasks.pcall) ~= 'function' then return resultError('sdk_unavailable', false) end
    local ok, fingerprint = tasks.pcall(function()
        if not timing().validateJob(job) or job.instance_id ~= self.ctx.instanceId then fail('invalid_job') end
        checkEnvelope(job)
        return Json.encode(job)
    end)
    if not ok then return resultError('invalid_job', false) end
    local seen = self.timingSeen[job.request_id]
    if seen then return resultError(seen.fingerprint == fingerprint and 'duplicate_request' or 'invalid_job', seen.written) end
    if self.timingSeenCount >= 2048 then return resultError('replay_limit', false) end
    -- All four IDs are reserved synchronously before the scheduler can yield.
    for _, rid in ipairs({job.request_id, job.apply.request_id, job.create.request_id, job.observation_request_id}) do
        if self.timingIds[rid] or self.snapshotSeen[rid] or self.maskSeen[rid]
            or self.snapshotCapabilities[rid] or self.snapshotOrigins[rid] then
            return resultError('snapshot_timing_probe_scope_mismatch', false)
        end
    end
    job = Json.decode(fingerprint)
    seen = {fingerprint=fingerprint, written=true}
    self.timingSeen[job.request_id], self.timingSeenCount = seen, self.timingSeenCount + 1
    for _, rid in ipairs({job.request_id, job.apply.request_id, job.create.request_id, job.observation_request_id}) do
        self.timingIds[rid] = true
    end
    local session = {ticket={}, cancelled=false, used={}}
    timingSessions[self], self.busy = session, true
    local api = {}
    function api.run(phase, hook)
        if session.cancelled then return resultError('cancelled', false) end
        local previous, previousHook = session.phase, session.hook
        if session.used[phase] or (previous and not (previous == 'apply' and phase == 'create')) then
            -- Internal sequencing failure is a parent fault, not a B1/A result.
            return nil, 'snapshot_timing_probe_scope_mismatch'
        end
        local child = phase == 'preflight' and job or phase == 'observation' and timing().observation(job) or job[phase]
        if not child then return nil, 'snapshot_timing_probe_scope_mismatch' end
        session.used[phase] = true
        session.phase, session.hook = phase, hook
        local childId
        if phase ~= 'preflight' then childId = child.request_id end
        host.child(childId)
        local called, result = tasks.pcall(self.execute, self, child, session.ticket)
        session.phase, session.hook = previous, previousHook
        host.child(previous == 'apply' and job.apply.request_id or nil)
        if not called then
            -- No child result exists to preserve. Use the original error domain;
            -- A/preflight is read-only, whereas an interrupted writer is unknown.
            return resultError('sdk_error', phase == 'apply' or phase == 'create')
        end
        return result -- Never relabel a result returned by the original executor.
    end
    function api.cancel() session.cancelled = true end
    function api.finish(stranded)
        session.cancelled = true
        if not stranded then timingSessions[self], self.busy = nil, false end
    end
    local called, result = tasks.pcall(timing().execute, job, api, host)
    if not called then
        api.cancel(); host.halt()
        result = resultError('snapshot_timing_probe_failed', true)
    end
    seen.written = result.may_have_written ~= false
    local bounded = tasks.pcall(function() checkEnvelope(envelope(job, result)) end)
    if not bounded then result = resultError('result_invalid', seen.written) end
    return result
end
function M.new(ctx)
    executorSequence = executorSequence + 1
    ctx = type(ctx) == 'table' and ctx or {}
    local executor = setmetatable({ctx={instanceId=ctx.instanceId, alive=ctx.alive, prepare=ctx.prepare, log=ctx.log,
            snapshotWriteStarted=ctx.snapshotWriteStarted},
        sequence=executorSequence, counter=0, ownedCopies={}, ownedCopyEpochs={}, workCopies={}, immutableCopies={},
        timingSeen={}, timingSeenCount=0, timingIds={},
        snapshotCapabilities={}, snapshotOrigins={}, snapshotSeen={}, snapshotSeenCount=0,
        maskSeen={}, maskSeenCount=0, busy=false}, Executor)
    timingKeys[executor] = ctx.timingKey
    return executor
end
-- No production caller uses this factory. The authorization window must supply
-- exact disposable catalog/photo identity; this is not an HTTP/MCP capability.
function M.newWbProbe(ctx, scope)
    local keys = {catalog_id=true, photo_id=true, path=true, request_id=true}
    if type(scope) ~= 'table' then error('invalid D30 scope', 0) end
    for key in pairs(scope) do if not keys[key] then error('invalid D30 scope', 0) end end
    for key in pairs(keys) do
        if not text(scope[key]) or #scope[key] > 4096 then error('invalid D30 scope', 0) end
    end
    if type(ctx) == 'table' and ctx.observe ~= nil and type(ctx.observe) ~= 'function' then
        error('invalid D30 observer', 0)
    end
    local executor = M.new(ctx)
    wbProbes[executor] = {scope=copy(scope), used=false, written=false,
        observe=type(ctx) == 'table' and ctx.observe or nil}
    return executor
end
return M
