-- Outbound-only Lightroom bridge. Requiring this module performs no SDK work.
local M = {}
local MAX_BYTES, MAX_SEEN = 1024 * 1024, 2048
local WIRE_DEPTH = 40 -- Python decode: root=0, including keys and scalar leaves.
local BACKOFF = {.5, 1, 2, 5}
local STATE_KEY = 'PALANTIR_BRIDGE_STATE'
local state = rawget(_G, STATE_KEY)
if type(state) ~= 'table' then
    state = {generation=0, anchor={}}
    rawset(_G, STATE_KEY, state)
end
-- A freshly loaded module invalidates old closures, including suspended SDK calls.
if state.current then state.current.active = false end
state.current = nil
state.generation = state.generation + 1
local owner = {}
state.owner = owner

local function finite(v) return type(v) == 'number' and v == v and math.abs(v) < math.huge end
local function text(v, limit)
    return type(v) == 'string' and #v <= (limit or 256) and v:find('%S') ~= nil and not v:find('%c')
end
local function sdkObject(v) return type(v) == 'table' or type(v) == 'userdata' end
local function importSDK(name)
    if type(import) ~= 'function' then return nil end
    local ok, value = pcall(import, name) -- Namespace imports never yield.
    if ok and sdkObject(value) then return value end
end
local function requireSDK(value, names)
    if not sdkObject(value) then error('sdk_unavailable', 0) end
    for _, name in ipairs(names) do
        if type(value[name]) ~= 'function' then error('sdk_unavailable', 0) end
    end
    return value
end
local function token(v)
    if type(v) == 'string' and #v <= 256 and v:match('^[%w_.:%-]+$') then return v end
    return '-'
end
local function liveRead(action) return action == 'live_selection' or action == 'export_preview' end
local function maskWrite(action) return action == 'mask_create' or action == 'mask_update' end
local timingKeys = setmetatable({}, {__mode='k'})
-- Generation-wide tombstone. No fingerprint can turn an internal child ID into
-- a claimable job, including after observeEpoch replaces its executor.
local timingReserved = {written=true}
local function timingProbe(action) return action == 'snapshot_timing_probe' end
local function snapshotWrite(action) return action == 'snapshot_write_probe' end
local function writes(action)
    return action == 'apply' or action == 'work_apply' or maskWrite(action) or snapshotWrite(action) or timingProbe(action)
end
local codes = {}
for name in ('ok started stopped disabled sdk_unavailable dependency_unavailable schedule_failed '
    .. 'sdk_error executor_error result_invalid transport_failed invalid_config epoch_changed '
    .. 'unknown_outcome duplicate_request replay_limit inflight_conflict cancelled '
    .. 'invalid_job instance_mismatch invalid_context backup_failed busy async_required '
    .. 'no_catalog no_selection selection_ambiguous multiple_selection target_mismatch '
    .. 'snapshot_invalid snapshot_unstable protected_photo file_unavailable token_expired '
    .. 'export_failed export_too_large export_cleanup_failed '
    .. 'stale_snapshot stale_token invalid_params param_unavailable virtual_copy_failed '
    .. 'module_not_ready readback_mismatch raw_vc_controller_write_blocked ownership_lost immutable_version master_changed '
    .. 'mask_unsupported mask_geometry_pending mask_ambiguous mask_not_found mask_readback_mismatch '
    .. 'snapshot_api_unavailable snapshot_probe_failed snapshot_write_probe_disabled '
    .. 'snapshot_write_probe_forbidden snapshot_write_probe_gate_required snapshot_write_probe_failed '
    .. 'snapshot_write_probe_scope_mismatch snapshot_timing_probe_failed '
    .. 'snapshot_timing_probe_scope_mismatch snapshot_timing_probe_disabled'):gmatch('%S+') do codes[name] = true end
local function log(run, action, id, code)
    -- All protected callbacks use LrTasks.pcall, even pure JSON/logging. The sole
    -- plain-pcall exception is a non-yielding namespace import. During an SDK
    -- bootstrap failure only this fixed, non-SDK diagnostic is emitted directly.
    local tasks = run and run.tasks or importSDK('LrTasks')
    local protect = tasks and type(tasks.pcall) == 'function' and tasks.pcall or function(fn) return fn() end
    protect(function()
        local epoch = run and run.unixMs
        if not finite(epoch) then epoch = os.time() * 1000 end
        local path = _PLUGIN and _PLUGIN.path
        if type(path) ~= 'string' then return end
        local line = string.format('PALANTIR_BRIDGE %.0f %s %s %s\n', epoch,
            token(action), token(id), codes[code] and code or 'executor_error')
        local file = io.open(path .. '/bridge.log', 'a')
        if not file then return end
        protect(function() file:write(line) end)
        protect(function() file:close() end)
    end)
end
function M.stop()
    if state.owner ~= owner then return end
    local run = state.current
    if run then run.active = false end -- Invalidate before any best-effort logging.
    state.current = nil
    state.generation = state.generation + 1
    if run then log(run, 'stop', run.instanceId, 'stopped') end
end
local Run = {}
Run.__index = Run
function Run:alive()
    return self.active and state.current == self and state.owner == owner
        and state.generation == self.generation and (not self.prefs or self.prefs.bridgeEnabled ~= false)
end
function Run:gate()
    if not self:alive() then error('cancelled', 0) end
end
function Run:call(fn, ...)
    self:gate()
    local a, b = fn(...)
    self:gate()
    return a, b
end
function Run:clock()
    local now = self:call(self.date.currentTime)
    if not finite(now) then error('sdk_unavailable', 0) end
    local unix
    if type(self.date.timeToPosixDate) == 'function' then
        unix = self:call(self.date.timeToPosixDate, now)
    else
        unix = now + 978307200 -- LrDate epoch: 2001-01-01; Unix epoch: 1970-01-01.
    end
    if not finite(unix) then error('sdk_unavailable', 0) end
    if self.pending and self.now and now < self.now then
        -- LrDate is a wall clock. A backward adjustment must not strand an ACK.
        self.pending.nextAt = now + BACKOFF[math.max(1, self.pending.failures)]
    end
    self.unixMs = math.floor(unix * 1000)
    self.now = now
    return now
end
function Run:object(value)
    return type(value) == 'table' and value ~= self.json.null and not self.json.isArray(value)
end
local function onlyKeys(value, keys)
    for key in pairs(value) do if not keys[key] then return false end end
    return true
end
local function transportFailed() error('transport_failed', 0) end
function Run:encode(value)
    local budget = MAX_BYTES
    local function visit(item, depth)
        budget = budget - 1 - (type(item) == 'string' and #item or 0)
        if depth > WIRE_DEPTH or budget < 0 then transportFailed() end
        if type(item) == 'table' and item ~= self.json.null then
            for key, child in pairs(item) do
                if type(key) == 'string' then visit(key, depth + 1) end
                visit(child, depth + 1)
            end
        end
    end
    visit(value, 0) -- Json's own 128-container limit is NOT Python's wire limit.
    local ok, body = self.tasks.pcall(self.json.encode, value)
    if not ok or type(body) ~= 'string' or #body > MAX_BYTES then transportFailed() end
    return body
end
function Run:post(route, body, pending)
    self:gate()
    local ok, response, headers = self.tasks.pcall(function()
        return self:call(self.http.post, self.url .. route, body, {
            {field='Content-Type', value='application/json'},
            {field='X-Palantir-Client', value='lightroom'},
        }, 'POST', 2)
    end)
    self:gate()
    if not ok or type(headers) ~= 'table' or headers.error ~= nil
        or type(response) ~= 'string' or #response > MAX_BYTES then transportFailed() end
    -- Only the exact locally frozen read result can inspect this one non-200
    -- response. Ordinary POSTs (including poll/prepare) keep their 200-only rule.
    local readMismatch = (headers.status == 409 or headers.status == '409')
        and route == 'result' and pending ~= nil and pending == self.pending
        and liveRead(pending.action) and text(pending.epoch)
        and pending.epoch == self.serverEpoch and body == pending.body
    if headers.status ~= 200 and headers.status ~= '200' and not readMismatch then transportFailed() end
    -- Never follow Location ourselves. SDK 5 API docs expose NO redirect switch:
    -- https://archive.stecman.co.nz/files/docs/lightroom-sdk/API-Reference/modules/LrHttp.html
    -- Hidden SDK/OS automatic redirects cannot be ruled out by this check.
    -- The response size limit is post-receive, not a streaming allocation limit.
    for key, header in pairs(headers) do
        if (type(key) == 'string' and key:lower() == 'location')
            or (type(header) == 'table' and type(header.field) == 'string'
                and header.field:lower() == 'location') then transportFailed() end
    end
    local decoded, value = self.tasks.pcall(self.json.decode, response)
    if not decoded or not self:object(value) or value.error ~= nil then transportFailed() end
    if readMismatch and (value.ok ~= false or value.code ~= 'session_mismatch'
        or value.may_have_written ~= true
        or not onlyKeys(value, {ok=true, code=true, may_have_written=true})) then transportFailed() end
    return value, readMismatch
end
local jobKeys = {protocol=true, instance_id=true, server_epoch=true, request_id=true,
    action=true, path=true, expected_token=true, params=true, target=true, workflow=true, mask=true,
    capability_request_id=true, operation=true, name=true, call=true, selector=true,
    origin_request_id=true, permit=true}
function Run:validJob(job)
    if self:object(job) and liveRead(job.action) then
        local keys = {protocol=true, instance_id=true, server_epoch=true, request_id=true, action=true}
        if job.action == 'export_preview' then keys.path, keys.max_edge = true, true end
        if not onlyKeys(job, keys) or job.protocol ~= 1 or job.instance_id ~= self.instanceId
            or job.server_epoch ~= self.serverEpoch or not text(job.request_id) then return false end
        if job.action == 'live_selection' then return true end
        return text(job.path, 4096) and (job.max_edge == nil or (finite(job.max_edge)
            and job.max_edge % 1 == 0 and job.max_edge >= 256 and job.max_edge <= 1280))
    end
    if self:object(job) and timingProbe(job.action) then
        return job.instance_id == self.instanceId and job.server_epoch == self.serverEpoch
            and require('SnapshotTimingProbe').validateJob(job)
    end
    if self:object(job) and require('LrOps').isAction(job.action) then
        return job.instance_id == self.instanceId and job.server_epoch == self.serverEpoch
            and require('LrOps').validateJob(job)
    end
    if not self:object(job) or not onlyKeys(job, jobKeys) or job.protocol ~= 1
        or job.instance_id ~= self.instanceId or job.server_epoch ~= self.serverEpoch
        or not text(job.request_id) or not text(job.path, 4096)
        or (job.action ~= 'snapshot' and job.action ~= 'apply' and job.action ~= 'sidecar_snapshot'
            and job.action ~= 'work_snapshot' and job.action ~= 'work_apply'
            and job.action ~= 'mask_snapshot' and job.action ~= 'snapshot_probe'
            and not snapshotWrite(job.action) and not maskWrite(job.action)) then return false end
    if snapshotWrite(job.action) then return require('SnapshotWriteProbe').validateJob(job) end
    for _, key in ipairs({'capability_request_id', 'operation', 'name', 'call', 'selector', 'origin_request_id', 'permit'}) do
        if job[key] ~= nil then return false end
    end
    if job.action == 'mask_snapshot' or maskWrite(job.action) then
        return require('NativeMasks').validateJob(job)
    end
    if job.mask ~= nil then return false end
    if job.expected_token ~= nil and not text(job.expected_token, 1024) then return false end
    if job.params ~= nil then
        if not self:object(job.params) then return false end
        local Params = require 'Params'
        if Params.mixedWb(job.params) then return false end
        local count = 0
        for key, value in pairs(job.params) do
            count = count + 1
            if count > 64 or not text(key) then return false end
            if Params.curvesByName[key] then
                -- Job targets use strict write policy, not historical SDK read shape.
                if not Params.validateCurve(value) then return false end
            elseif Params.modesByName[key] then
                if not Params.validateMode(key, value) then return false end
            elseif Params.relativeWbByName[key] then
                if not Params.validateRelativeWb(value) then return false end
            elseif not finite(value) then return false end
        end
    end
    if job.target ~= nil then
        local t = job.target
        if not self:object(t) or not onlyKeys(t, {catalog_id=true, photo_id=true, path=true})
            or not text(t.catalog_id, 4096) or not text(t.photo_id) or not text(t.path, 4096) then return false end
    end
    if job.action == 'work_apply' then
        local flow = job.workflow
        if not self:object(flow) or not onlyKeys(flow, {mode=true, session_id=true, candidate_id=true, version=true, copy_name=true})
            or type(flow.mode) ~= 'string'
            or not ({work=true, continue=true, version=true, replay=true})[flow.mode]
            or not finite(flow.version) or flow.version % 1 ~= 0
            or flow.version < 0 or flow.version > 999999 then return false end
        for _, key in ipairs({'session_id', 'candidate_id'}) do
            local id = flow[key]
            if type(id) ~= 'string' or #id < 1 or #id > 40 or id:find('[^a-z0-9_-]') then return false end
        end
        if flow.copy_name ~= nil then
            local cn = flow.copy_name
            if type(cn) ~= 'string' or #cn > 33 or not cn:find('^Palantir [A-Za-z0-9_-]+$') then return false end
        end
        if not self:object(job.params) or (flow.mode == 'continue' and next(job.params) == nil)
            or (flow.mode == 'replay' and next(job.params) ~= nil) then return false end
    elseif job.workflow ~= nil then return false end
    if (job.action == 'work_snapshot' or job.action == 'snapshot_probe')
        and (job.target == nil or job.params ~= nil or job.expected_token ~= nil) then
        return false
    end
    if job.action == 'sidecar_snapshot' and (job.target ~= nil or job.params ~= nil or job.expected_token ~= nil) then
        return false
    end
    if (job.action == 'apply' or job.action == 'work_apply')
        and (job.expected_token == nil or job.params == nil or job.target == nil) then
        return false
    end
    return true
end
function Run:envelope(id)
    return {protocol=1, instance_id=self.instanceId, server_epoch=self.serverEpoch, request_id=id}
end
function Run:observeEpoch(epoch)
    if epoch == self.serverEpoch then return end
    if self.timingActive or self.timingAborted then
        -- Invalidate child guards without replacing the in-flight executor or
        -- currentJob. This generation stays heartbeat-only after an epoch loss.
        self.epochMarker, self.timingAborted, self.halted = {}, true, true
        if self.pending then log(self, 'result', self.pending.id, 'unknown_outcome'); self.pending = nil end
        return
    end
    if self.pending then log(self, 'result', self.pending.id, 'unknown_outcome') end
    self.pending, self.executor, self.currentJob, self.maskResult = nil, nil, nil, nil
    self.serverEpoch, self.epochMarker = epoch, {}
    -- Seen IDs and a safety halt persist for the ENTIRE generation, not just epoch.
    local marker = self.epochMarker
    log(self, 'epoch', self.instanceId, 'epoch_changed')
    timingKeys[self] = {}
    self.executor = self:call(self.commands.new, {
        instanceId=self.instanceId, timingKey=timingKeys[self],
        alive=function() return self:alive() and self.epochMarker == marker end,
        prepare=function(job, before)
            self:gate()
            local current = self.currentJob
            if self.epochMarker ~= marker or not self:validJob(job) or not current
                or not writes(job.action) or snapshotWrite(job.action) or timingProbe(job.action)
                or not self:object(before) then transportFailed() end
            local id = job.request_id
            if timingProbe(current.action) then
                if self.timingChild ~= current.apply.request_id or job.action ~= 'apply'
                    or self:encode(job) ~= self:encode(current.apply) then transportFailed() end
                id = current.request_id -- Existing /prepare(before), parent envelope only.
            elseif current.request_id ~= job.request_id or current.action ~= job.action then transportFailed() end
            local payload = self:envelope(id); payload.before = before
            local ack = self:post('prepare', self:encode(payload))
            self:gate()
            if self.epochMarker ~= marker or ack.ok ~= true or not text(ack.backup_path, 4096)
                or not onlyKeys(ack, {ok=true, backup_path=true}) then transportFailed() end
            return ack
        end,
        -- B1 has no backup route in the current transport contract. Do not
        -- supply snapshotWritePrepare or reuse Apply's prepare above.
        snapshotWriteStarted=function()
            -- Non-yielding replay flag; called immediately before the SDK mutator.
            self:gate()
            local job = self.currentJob
            if self.epochMarker ~= marker or not job then error('cancelled', 0) end
            if timingProbe(job.action) then
                if self.timingChild ~= job.create.request_id then error('cancelled', 0) end
            elseif not snapshotWrite(job.action) then error('cancelled', 0) end
            self.seen[job.request_id].written = true
        end,
        log=function(code)
            self:gate()
            log(self, self.currentJob and self.currentJob.action or 'bridge',
                self.currentJob and self.currentJob.request_id or self.instanceId, code)
        end,
    })
    if not sdkObject(self.executor) or type(self.executor.execute) ~= 'function' then error('sdk_error', 0) end
end
function Run:retryResult()
    local pending = self.pending
    if not pending or self.now < pending.nextAt then return end
    self:gate()
    local ok, outcome = self.tasks.pcall(function()
        local ack, readMismatch = self:post('result', pending.body, pending)
        if readMismatch then
            -- Completed ephemeral reads may have expired after losing their ACK.
            -- The error has no epoch: a fresh, heartbeat-only poll must bind it
            -- before abandoning this result. This is NOT successful delivery.
            local response = self:post('poll', self:encode({protocol=1, instance_id=self.instanceId, ready=false}))
            if response.protocol ~= 1 or not text(response.server_epoch)
                or not onlyKeys(response, {protocol=true, server_epoch=true, job=true})
                or response.job ~= false then transportFailed() end
            self:observeEpoch(response.server_epoch)
            if self.pending ~= pending then return end -- Normal epoch change already discarded/logged it.
            if response.server_epoch ~= pending.epoch then transportFailed() end
            return 'unknown_outcome'
        end
        if ack.ok ~= true or not onlyKeys(ack, {ok=true}) then transportFailed() end
        return 'ok'
    end)
    self:gate()
    if self.pending ~= pending then return end
    if ok then
        self.pending = nil
        log(self, 'result', pending.id, outcome)
    else
        pending.failures = math.min(pending.failures + 1, #BACKOFF)
        pending.nextAt = self:clock() + BACKOFF[pending.failures]
        log(self, 'result', pending.id, 'transport_failed')
    end
end
function Run:timingHeartbeat()
    self:gate()
    self:clock()
    if self.now >= (self.timingHeartbeatAt or 0) + .5 then
        self.timingHeartbeatAt = self.now
        local response = self:post('poll', self:encode({protocol=1, instance_id=self.instanceId, ready=false}))
        if response.protocol ~= 1 or not text(response.server_epoch)
            or not onlyKeys(response, {protocol=true, server_epoch=true, job=true})
            or response.job ~= false then transportFailed() end
        self:observeEpoch(response.server_epoch)
    end
end
function Run:execute(job)
    self:gate()
    local action, epoch = job.action, job.server_epoch -- Capture origin before yielding to the executor.
    -- Mark BEFORE any possible execution yield/exception. Never evict these IDs.
    local native = job.action == 'mask_snapshot' or maskWrite(job.action)
    -- Exact canonical JSON, not a collision-prone hash. Probe/native jobs retain
    -- fingerprints; legacy jobs keep their original generation-wide seen bit.
    local timed, signature = timingProbe(job.action), snapshotWrite(job.action)
    local rejected
    if timed then
        local fingerprint = self:encode(job)
        local ids = {job.request_id, job.apply.request_id, job.create.request_id, job.observation_request_id}
        -- From capacity/collision checks through ALL reservations: pure table
        -- bookkeeping only. No clock, log, pcall, SDK or scheduler yield.
        if MAX_SEEN - self.seenCount < 4 then rejected = 'replay_limit'
        else
            for _, id in ipairs(ids) do
                if self.seen[id] then rejected = 'snapshot_timing_probe_scope_mismatch'; break end
            end
        end
        if not rejected then
            self.seen[job.request_id] = {fingerprint=fingerprint, epoch=self.serverEpoch, written=true}
            for i = 2, 4 do self.seen[ids[i]] = timingReserved end
            self.seenCount = self.seenCount + 4
        else
            -- The poll already claimed this parent. ACK a frozen refusal rather
            -- than silently abandoning the slot; never claim again this generation.
            self.halted = true
            if not self.seen[job.request_id] and self.seenCount < MAX_SEEN then
                self.seen[job.request_id] = {fingerprint=fingerprint, epoch=self.serverEpoch, written=false}
                self.seenCount = self.seenCount + 1
            end
        end
    else
        self.seen[job.request_id] = (native or signature) and {fingerprint=self:encode(job),
            epoch=self.serverEpoch, written=not signature and writes(job.action)} or true
        self.seenCount = self.seenCount + 1
    end
    self.currentJob = job
    log(self, job.action, job.request_id, 'started')
    local marker = self.epochMarker
    local ok, result = self.tasks.pcall(function()
        if rejected then return {ok=false, code=rejected, may_have_written=false} end
        if timed then
            self.timingActive, self.timingHeartbeatAt = true, self.now
            return self.executor:executeTiming(job, timingKeys[self], {
                tasks=self.tasks, context=self.context, date=self.date, supervisor=self.task,
                alive=function() return self:alive() and self.epochMarker == marker end,
                heartbeat=function() self:timingHeartbeat() end,
                child=function(id) self.timingChild = id end,
                halt=function() self.halted, self.timingAborted = true, true end,
            })
        end
        return self:call(self.executor.execute, self.executor, job)
    end)
    self.timingActive, self.timingChild = nil, nil
    self:gate()
    self.currentJob = nil
    if timed and self.epochMarker ~= marker then
        log(self, job.action, job.request_id, 'unknown_outcome'); return
    end
    self:clock() -- Execution may yield: completion logs need the actual finish time.
    local written = signature and self.seen[job.request_id].written or (not signature and writes(job.action))
    if timed and ok and self:object(result) and type(result.may_have_written) == 'boolean' then
        written = result.may_have_written
    end
    if timed and not rejected then self.seen[job.request_id].written = written end
    if signature and self:object(result) and result.may_have_written == true then written = true end
    if signature then self.seen[job.request_id].written = written end
    if not ok or not self:object(result) or type(result.ok) ~= 'boolean' then
        result = {ok=false, code=timed and 'snapshot_timing_probe_failed' or 'sdk_error', may_have_written=written}
    end
    local payload = self:envelope(job.request_id); payload.result = result
    local encoded, body = self.tasks.pcall(self.encode, self, payload)
    if not encoded then
        payload.result = {ok=false, code='result_invalid', may_have_written=written}
        body = self:encode(payload)
    end
    -- Retain only the latest native response (at most MAX_BYTES), independently
    -- of ACK state. A repeated identical claim can converge on the exact result
    -- without reissuing a token or replaying SDK work. Seen IDs are never evicted.
    if native then self.maskResult = {id=job.request_id, epoch=self.serverEpoch, body=body} end
    -- Cache exact bytes in memory before the first POST; reuse them after a lost ACK.
    self.pending = {id=job.request_id, action=action, epoch=epoch, body=body, failures=0, nextAt=self.now}
    log(self, job.action, job.request_id, payload.result.code)
    self:retryResult()
end
function Run:tick()
    self:clock()
    -- Retry first. A later poll may reveal a restart; the old epoch result is then
    -- discarded, never executed again. Python must classify stale results as unknown.
    self:retryResult()
    if self.seenCount >= MAX_SEEN and not self.halted then
        -- No eviction: stop claiming BOTH snapshot and apply for this generation.
        -- Continue heartbeat/epoch refresh and log the limit only once.
        self.halted = true; log(self, 'poll', self.instanceId, 'replay_limit')
    end
    local ready = self.pending == nil and not self.halted and not self.currentJob
        and not self.timingActive and self.seenCount < MAX_SEEN
    local response = self:post('poll', self:encode({protocol=1, instance_id=self.instanceId, ready=ready}))
    if response.protocol ~= 1 or not text(response.server_epoch)
        or not onlyKeys(response, {protocol=true, server_epoch=true, job=true})
        or (response.job ~= false and not self:object(response.job)) then transportFailed() end
    self:observeEpoch(response.server_epoch)
    if response.job == false then return end
    local job = response.job
    if not self:validJob(job) then transportFailed() end
    if not ready then
        -- ready=false is heartbeat-only even after Python has committed/released
        -- its slot. Check the SENT flag: observing a new epoch can clear pending.
        if not self.halted then
            self.halted = true; log(self, 'poll', job.request_id, 'inflight_conflict')
        end
        return
    end
    local seen = self.seen[job.request_id]
    if seen then
        if type(seen) == 'table' or job.action == 'mask_snapshot' or maskWrite(job.action) or snapshotWrite(job.action) or timingProbe(job.action) then
            -- Cross-action/epoch IDs are not safe to replay. Return one small,
            -- ACK-retryable terminal outcome for the claimed slot, then halt new
            -- claims for this generation (heartbeat and result ACK still run).
            local reserved = seen == timingReserved
            local identical = not reserved and type(seen) == 'table' and seen.epoch == self.serverEpoch
                and seen.fingerprint == self:encode(job)
            local code = (reserved or identical) and 'duplicate_request' or 'invalid_job'
            local payload = self:envelope(job.request_id)
            -- Preserve the old tombstone's uncertainty without giving a strictly
            -- read-only claim an un-ACKable write result. Native mask replay has
            -- its own existing protocol exception; keep that behavior unchanged.
            payload.result = {ok=false, code=code,
                may_have_written=(writes(job.action) or job.action == 'mask_snapshot')
                    and (seen == true or seen.written == true)}
            self.halted = true
            local cached = self.maskResult
            local body = not snapshotWrite(job.action) and not timingProbe(job.action)
                and identical and cached and cached.id == job.request_id
                and cached.epoch == self.serverEpoch and cached.body or self:encode(payload)
            self.pending = {id=job.request_id, action=job.action, epoch=job.server_epoch,
                body=body, failures=0, nextAt=self.now}
            log(self, 'poll', job.request_id, code)
            self:retryResult()
        else
            log(self, 'poll', job.request_id, 'duplicate_request') -- Preserve D3 behavior.
        end
        return
    end
    self:execute(job)
end
local DEFAULT_BRIDGE_PORT = 8766
local MAX_ENDPOINT_BYTES = 4096
local function validPort(port)
    return finite(port) and port >= 1 and port <= 65535 and port == math.floor(port)
end
function Run:discoverEndpointPath()
    local home
    local pathUtils = self.pathUtils or importSDK('LrPathUtils')
    if pathUtils and type(pathUtils.getStandardFilePath) == 'function' then
        local ok, value = self.tasks.pcall(pathUtils.getStandardFilePath, 'home')
        if ok and type(value) == 'string' and #value > 0 then home = value end
    end
    if not home then
        home = os.getenv('USERPROFILE') or os.getenv('HOME')
    end
    if type(home) ~= 'string' or #home == 0 then return nil end
    if pathUtils and type(pathUtils.child) == 'function' then
        local p = home
        for _, seg in ipairs({'.local', 'state', 'palantir-mcp', 'bridge', 'endpoint.json'}) do
            local ok, nextPath = self.tasks.pcall(pathUtils.child, p, seg)
            if not ok or type(nextPath) ~= 'string' or #nextPath == 0 then return nil end
            p = nextPath
        end
        return p
    end
    return home:gsub('[/\\]+$', '') .. '/.local/state/palantir-mcp/bridge/endpoint.json'
end
function Run:readDiscoveredPort()
    local path = self:discoverEndpointPath()
    if type(path) ~= 'string' or #path == 0 then return nil end
    local raw
    local fileUtils = self.fileUtils or importSDK('LrFileUtils')
    if fileUtils and type(fileUtils.readFile) == 'function' then
        local ok, content = self.tasks.pcall(fileUtils.readFile, path)
        if ok and type(content) == 'string' then raw = content end
    else
        local ok, content = self.tasks.pcall(function()
            local f = io.open(path, 'rb')
            if not f then return nil end
            local data = f:read(MAX_ENDPOINT_BYTES + 1)
            f:close()
            return data
        end)
        if ok and type(content) == 'string' then raw = content end
    end
    if type(raw) ~= 'string' or #raw == 0 or #raw > MAX_ENDPOINT_BYTES then return nil end
    local ok, data = self.tasks.pcall(self.json.decode, raw)
    if not ok or not self:object(data) then return nil end
    if data.protocol ~= 1 or data.host ~= '127.0.0.1' then return nil end
    if not validPort(data.port) then return nil end
    return math.floor(data.port)
end
function Run:resolvePort()
    local explicit = self.prefs and self.prefs.bridgePort
    if explicit ~= nil and explicit ~= DEFAULT_BRIDGE_PORT then
        return math.floor(explicit)
    end
    local discovered = self:readDiscoveredPort()
    if discovered ~= nil then return discovered end
    return DEFAULT_BRIDGE_PORT
end
function Run:loop()
    self:gate()
    self.prefs = self:call(self.prefsSDK.prefsForPlugin)
    if not sdkObject(self.prefs) then error('sdk_unavailable', 0) end
    if self.prefs.bridgeEnabled == false then log(self, 'start', '-', 'disabled'); return end
    local prefPort = self.prefs.bridgePort
    if prefPort ~= nil and not validPort(prefPort) then
        log(self, 'start', '-', 'invalid_config'); return
    end
    self.port = self:resolvePort()
    self.url = 'http://127.0.0.1:' .. string.format('%d', self.port) .. '/bridge/'
    self:clock()
    self.instanceId = string.format('%.0f', self.unixMs) .. ':'
        .. tostring(state.anchor):gsub('^table:%s*', '') .. ':' .. tostring(self.generation)
    log(self, 'start', self.instanceId, 'started')
    local failures = 0
    while self:alive() do
        local ok, err = self.tasks.pcall(function() self:tick() end)
        self:gate()
        local delay = .5
        if ok then
            failures = 0
        elseif err == 'transport_failed' then
            local nextPort = self:resolvePort()
            if nextPort ~= self.port then
                self.port = nextPort
                self.url = 'http://127.0.0.1:' .. string.format('%d', nextPort) .. '/bridge/'
                failures = 0
                delay = .2
            else
                failures = math.min(failures + 1, #BACKOFF)
                delay = BACKOFF[failures]
            end
            log(self, 'poll', self.instanceId, 'transport_failed')
        else
            error('sdk_error', 0)
        end
        -- Pending result has its own .5/1/2/5 schedule. Healthy heartbeat stays .5s.
        self:call(self.tasks.sleep, delay)
    end
end
function M.start()
    if state.owner ~= owner then return false end
    if state.current and state.current.active then return true end
    local run, reason = nil, 'sdk_unavailable'
    local tasks = importSDK('LrTasks')
    if not tasks or type(tasks.pcall) ~= 'function' then
        log(nil, 'start', '-', reason)
        return false
    end
    local ok = tasks.pcall(function()
        requireSDK(tasks, {'pcall', 'sleep', 'startAsyncTaskWithoutErrorHandler'})
        local context = requireSDK(importSDK('LrFunctionContext'), {'callWithContext'})
        local http = requireSDK(importSDK('LrHttp'), {'post'})
        local prefs = requireSDK(importSDK('LrPrefs'), {'prefsForPlugin'})
        local date = requireSDK(importSDK('LrDate'), {'currentTime'})
        reason = 'dependency_unavailable'
        local json, commands = require 'Json', require 'BridgeCommands'
        requireSDK(json, {'encode', 'decode', 'isArray'}); requireSDK(commands, {'new'})
        state.generation = state.generation + 1
        run = setmetatable({active=true, generation=state.generation, tasks=tasks, context=context,
            http=http, prefsSDK=prefs, date=date, json=json, commands=commands, seen={}, seenCount=0}, Run)
        state.current = run
        reason = 'schedule_failed'
        tasks.startAsyncTaskWithoutErrorHandler(function()
            run.task = coroutine.running() -- outer SDK task identity, before any pcall/context helper
            -- Context creation, teardown, HTTP, executor and sleep are all caught;
            -- never install the SDK's default error dialog handler.
            local completed = tasks.pcall(function()
                run:gate()
                context.callWithContext('PalantirBridge', function() run:loop() end)
                run:gate()
            end)
            if not completed and run.active and state.current == run then
                log(run, 'bridge', run.instanceId, 'sdk_error')
            end
            run.active = false
            if state.current == run then state.current = nil end
        end, 'PalantirBridge')
    end)
    if not ok then
        if run then run.active = false end
        if state.current == run then state.current = nil end
        log(run, 'start', run and run.instanceId, reason)
    end
    return ok
end
return M
