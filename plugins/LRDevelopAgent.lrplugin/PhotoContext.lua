-- Run inside the caller's Runtime.async task/context. No task or catalog writes
-- are started here. LrTasks.pcall (never Lua pcall) protects yielding SDK work.
local Jpeg = require 'Jpeg'
local Base64 = require 'Base64'
local Params = require 'Params'
local Json = require 'Json'
local PhotoContext = {}
local MAX_BYTES, MAX_EDGE, THUMBNAIL_TIMEOUT_MS = 8 * 1024 * 1024, 1024, 20000
local directorySequence = 0
local cancellations = setmetatable({}, { __mode = 'k' })
-- Only derived post-write expectations allow curve readback tolerance. Original
-- analysis snapshots retain exact drift detection for every SDK field.
local curveTargets = setmetatable({}, { __mode = 'k' })
-- Even after cancellation/timeout, keep the SDK request alive until its callback.
-- A late callback only releases this handle; it cannot export, upload or edit.
local thumbnailRequests = {}

local function fail(message)
    error(message, 0)
end

local function sdk(name)
    -- import only loads a namespace; it does not call a yielding SDK operation.
    local ok, value = pcall(import, name)
    if not ok or value == nil then fail('当前 Lightroom 缺少 ' .. name .. '，请使用支持所需 API 的 SDK 6+ 版本。') end
    return value
end

local function method(object, name, label)
    local kind = type(object)
    if (kind ~= 'table' and kind ~= 'userdata') or type(object[name]) ~= 'function' then
        fail('当前 Lightroom 缺少 ' .. label .. '.' .. name .. '，请升级到支持此 API 的版本（SDK 6+）。')
    end
    return object[name]
end

local function checkCancelled(isCancelled)
    if isCancelled and isCancelled() then fail('操作已取消，未继续处理照片。') end
end

local function nowMs(date)
    return method(date, 'currentTime', 'LrDate')() * 1000
end

-- Preserve every setting, including arrays, local masks and future SDK fields.
-- Detach nested tables: SDKs/mocks may reuse and mutate the table they returned.
local function copy(value, seen)
    if value == Json.null then return value end
    if type(value) ~= 'table' then
        local kind = type(value)
        if kind ~= 'nil' and kind ~= 'string' and kind ~= 'boolean'
            and (kind ~= 'number' or not Params.finite(value)) then
            fail('开发参数包含不支持的值类型，无法安全保存快照。')
        end
        return value
    end
    seen = seen or {}
    if seen[value] then return seen[value] end
    -- Like BridgeCommands.copy, detach SDK tables without retaining SDK
    -- metatables. Plain sequences encode as arrays and empty tables as objects;
    -- explicit Json arrays/null also retain their JSON meaning (including []).
    local result = Json.isArray(value) and Json.array() or {}
    seen[value] = result
    for key, item in pairs(value) do
        if type(key) ~= 'string' and type(key) ~= 'number' and type(key) ~= 'boolean' then
            fail('开发参数包含不支持的键类型，无法安全保存快照。')
        end
        result[key] = copy(item, seen)
    end
    return result
end

local function equal(a, b, seen)
    if type(a) ~= type(b) then return false end
    if type(a) ~= 'table' or a == Json.null or b == Json.null then return a == b end
    if next(a) == nil and next(b) == nil and Json.isArray(a) ~= Json.isArray(b) then return false end
    seen = seen or {}
    if seen[a] and seen[a][b] then return true end
    seen[a] = seen[a] or {}
    seen[a][b] = true
    for key, value in pairs(a) do
        if not equal(value, rawget(b, key), seen) then return false end
    end
    for key in pairs(b) do
        if rawget(a, key) == nil then return false end
    end
    return true
end

-- Curve writes may change only explicit targets and the derived Custom name.
-- Full background comparison includes missing fields and unknown nested settings.
function PhotoContext.assertUnrequested(before, actual, patch)
    for key, value in pairs(before) do
        if patch[key] == nil and not equal(value, actual[key]) then
            fail('Lightroom 修改了未请求字段 ' .. tostring(key) .. '，未同步边车。')
        end
    end
    for key, value in pairs(actual) do
        if patch[key] == nil and not equal(value, before[key]) then
            fail('Lightroom 添加或修改了未请求字段 ' .. tostring(key) .. '，未同步边车。')
        end
    end
end

-- LrC 15.4 can return nil for the primary in async tasks. Only a UNIQUE
-- getTargetPhotos entry is a fallback; plugin Apply must never accept multiselect.
local function targetPhoto(catalog)
    local photo = method(catalog, 'getTargetPhoto', 'LrCatalog')(catalog)
    local targets = method(catalog, 'getTargetPhotos', 'LrCatalog')(catalog)
    if type(targets) ~= 'table' then fail('无法确认照片选择，请只选择一张照片。') end
    if next(targets) == nil and photo == nil then return nil end
    for key in pairs(targets) do
        if key ~= 1 then fail('请只选择一张照片；插件应用不支持多选。') end
    end
    local only = targets[1]
    if type(only) ~= 'table' and type(only) ~= 'userdata' then
        fail('无法确认照片选择，请只选择一张照片。')
    end
    if photo == nil then return only end
    if photo ~= only and (photo.localIdentifier == nil or only.localIdentifier == nil
        or photo.localIdentifier ~= only.localIdentifier) then
        fail('当前照片选择不一致，请只选择一张照片。')
    end
    return photo
end

local function assertIdentity(snapshot, application)
    local catalog = method(application, 'activeCatalog', 'LrApplication')()
    if snapshot.catalogPath ~= nil then
        if not catalog or type(catalog.getPath) ~= 'function'
            or catalog:getPath() ~= snapshot.catalogPath then
            fail('当前目录已切换，请重新分析照片。')
        end
    elseif catalog ~= snapshot.catalog then
        fail('当前目录已切换，请重新分析照片。')
    end
    local photo = targetPhoto(catalog)
    -- SDK wrappers may be recreated; compare their catalog-local identity, not
    -- rawequal. Never use file path alone (virtual copies share original paths).
    if photo ~= snapshot.photo then
        local id = photo and photo.localIdentifier
        if id == nil or snapshot.photo.localIdentifier == nil or id ~= snapshot.photo.localIdentifier then
            fail('当前照片已切换，请重新分析照片。')
        end
    end
    return photo
end

-- Derive the expected post-write state solely from the analysis snapshot and
-- planned SDK patch. Never bless a fresh catalog read as the expected state.
function PhotoContext.afterApply(snapshot, settings)
    if type(snapshot) ~= 'table' or type(snapshot.settings) ~= 'table'
        or snapshot.settings == Json.null or Json.isArray(snapshot.settings)
        or type(settings) ~= 'table' or settings == Json.null or Json.isArray(settings) then
        fail('照片快照或预期开发参数无效，请重新分析照片。')
    end
    local after, seen = {}, {}
    seen[snapshot] = after
    for key, value in pairs(snapshot) do
        -- SDK handles are identities, not data to clone.
        after[key] = (key == 'catalog' or key == 'photo') and value or copy(value, seen)
    end
    for key, value in pairs(copy(settings)) do after.settings[key] = value end
    local targets = {}
    for key in pairs(curveTargets[snapshot] or {}) do targets[key] = true end
    for key in pairs(settings) do if Params.curvesByName[key] then targets[key] = true end end
    if next(targets) then curveTargets[after] = targets end
    cancellations[after] = cancellations[snapshot]
    return after
end

function PhotoContext.assertUnchanged(snapshot)
    if type(snapshot) ~= 'table' or snapshot.catalog == nil or snapshot.photo == nil
        or type(snapshot.settings) ~= 'table' or type(snapshot.path) ~= 'string' then
        fail('照片快照无效，请重新分析照片。')
    end
    local isCancelled = cancellations[snapshot]
    checkCancelled(isCancelled)
    local application, files = sdk('LrApplication'), sdk('LrFileUtils')
    local photo = assertIdentity(snapshot, application)
    local path = method(photo, 'getRawMetadata', 'LrPhoto')(photo, 'path')
    if path ~= snapshot.path then fail('原始照片路径已改变，请重新分析照片。') end
    if method(files, 'exists', 'LrFileUtils')(path) ~= 'file' then
        fail('找不到原始照片文件，请先连接原片所在磁盘。')
    end
    local settings = method(photo, 'getDevelopSettings', 'LrPhoto')(photo)
    local matches = equal(snapshot.settings, settings)
    local targets = curveTargets[snapshot]
    if not matches and targets and type(settings) == 'table' then
        matches = true
        for key, value in pairs(snapshot.settings) do
            if targets[key] then
                if not Params.curveEqual(value, settings[key]) then matches = false end
            elseif not equal(value, settings[key]) then matches = false end
        end
        for key in pairs(settings) do if snapshot.settings[key] == nil then matches = false end end
    end
    if not matches then fail('照片开发参数已改变，请重新分析照片。') end
    -- Metadata getters can yield. Recheck identity/cancellation after they return.
    assertIdentity(snapshot, application)
    checkCancelled(isCancelled)
    return true, photo
end

local function jpegDimensions(bytes)
    if type(bytes) ~= 'string' or #bytes == 0 then fail('Lightroom 未返回有效的 JPEG 预览。') end
    if #bytes > MAX_BYTES then fail('JPEG 预览超过 8 MiB，已拒绝处理。') end
    local ok, width, height = pcall(Jpeg.dimensions, bytes) -- Pure Lua, no yield.
    if not ok then fail('Lightroom 返回的 JPEG 尺寸信息无效。') end
    return width, height
end

local function thumbnail(photo, isCancelled, tasks, date)
    local state = { active = true, done = false }
    local started = nowMs(date)
    local ok, result = tasks.pcall(function()
        checkCancelled(isCancelled)
        local request = photo:requestJpegThumbnail(MAX_EDGE, MAX_EDGE, function(bytes)
            -- Callback is deliberately non-yielding and performs no SDK work.
            thumbnailRequests[state] = nil
            if state.active and not state.done then
                state.bytes, state.done = bytes, true
            end
        end)
        -- Some implementations invoke the callback before returning the handle.
        if not state.done then
            thumbnailRequests[state] = request
            if request == nil then
                checkCancelled(isCancelled)
                return nil -- No pending SDK request; rendering can still succeed.
            end
        end
        while true do
            checkCancelled(isCancelled)
            -- A completed callback must still be validated, even if the waiter
            -- resumes at the deadline. Only a pending request can time out.
            if state.done then return state.bytes end
            if nowMs(date) - started >= THUMBNAIL_TIMEOUT_MS then
                return nil -- Retain the handle until the inactive callback releases it.
            end
            tasks.sleep(0.05)
        end
    end)
    state.active, state.bytes = false, nil
    if not ok then fail(result) end
    if result == '' then return nil end
    return result
end

local function exportSettings(directory)
    return {
        -- The unprefixed destination keys work on the locally verified LR build;
        -- retain the SDK/preset LR_export_* equivalents for other SDK versions.
        export_destinationType = 'specificFolder',
        export_destinationPathPrefix = directory,
        export_destinationPathSuffix = '',
        export_useSubfolder = false,
        LR_export_destinationType = 'specificFolder',
        LR_export_destinationPathPrefix = directory,
        LR_export_destinationPathSuffix = '',
        LR_export_useSubfolder = false,
        LR_format = 'JPEG',
        LR_export_colorSpace = 'sRGB',
        LR_export_quality = 0.8,
        LR_jpeg_useLimitSize = false,
        LR_size_doConstrain = true,
        LR_size_resizeType = 'longEdge',
        LR_size_maxWidth = MAX_EDGE,
        LR_size_maxHeight = MAX_EDGE,
        LR_size_units = 'pixels',
        LR_size_doNotEnlarge = true,
        LR_outputSharpeningOn = false,
        LR_minimizeEmbeddedMetadata = true,
        LR_removeLocationMetadata = true,
        LR_watermarking_enabled = false,
        LR_reimportExportedPhoto = false,
        LR_renamingTokensOn = true,
        LR_tokens = '{{custom_token}}',
        LR_tokenCustomString = 'preview',
        LR_collisionHandling = 'overwrite',
    }
end

local function exportPreview(snapshot, isCancelled, tasks, date, files)
    local paths, factory = sdk('LrPathUtils'), sdk('LrExportSession')
    for _, name in ipairs({ 'getStandardFilePath', 'child', 'parent' }) do method(paths, name, 'LrPathUtils') end
    for _, name in ipairs({ 'createAllDirectories', 'delete', 'exists' }) do method(files, name, 'LrFileUtils') end
    -- Some SDK constructors hide their metatable. Check the namespace kind,
    -- then let the enclosing yield-safe pcall catch constructor failures.
    if type(factory) ~= 'function' and type(factory) ~= 'table' and type(factory) ~= 'userdata' then
        fail('当前 Lightroom 缺少可调用的 LrExportSession，请升级到支持此 API 的版本。')
    end
    local directory, handle
    local ok, result = tasks.pcall(function()
        PhotoContext.assertUnchanged(snapshot)
        checkCancelled(isCancelled)
        local root = paths.getStandardFilePath('temp')
        if type(root) ~= 'string' or root == '' then fail('无法取得系统临时目录。') end
        local candidate
        repeat
            checkCancelled(isCancelled)
            directorySequence = directorySequence + 1
            candidate = paths.child(root, string.format('lr-develop-agent-%.0f-%d', nowMs(date), directorySequence))
        until not files.exists(candidate)
        checkCancelled(isCancelled)
        -- Ownership is established before creation so a partially failed create
        -- is cleaned too. Never claim or delete a pre-existing directory.
        directory = candidate
        files.createAllDirectories(directory)
        if files.exists(directory) ~= 'directory' then fail('无法创建预览临时目录。') end
        checkCancelled(isCancelled)
        local session = factory {
            photosToExport = { snapshot.photo },
            exportSettings = exportSettings(directory),
        }
        method(session, 'doExportOnCurrentTask', 'LrExportSession')
        method(session, 'renditions', 'LrExportSession')
        PhotoContext.assertUnchanged(snapshot)
        checkCancelled(isCancelled)
        session:doExportOnCurrentTask()
        -- LR's render calls are not forcibly interruptible here. On return from
        -- any yield, cancellation wins; only cleanup may run afterwards.
        checkCancelled(isCancelled)
        local count, bytes = 0, nil
        for _, rendition in session:renditions { stopOnError = true } do
            checkCancelled(isCancelled)
            count = count + 1
            if count > 1 then fail('预览导出返回了多张照片，已拒绝处理。') end
            method(rendition, 'waitForRender', 'LrExportRendition')
            local rendered, path = rendition:waitForRender()
            checkCancelled(isCancelled)
            if rendered ~= true or type(path) ~= 'string' or path == '' then fail('Lightroom 预览渲染失败。') end
            if paths.parent(path) ~= directory or path == snapshot.path then
                fail('预览导出路径不在专用临时目录内，已拒绝读取。')
            end
            if files.exists(path) ~= 'file' then fail('找不到已渲染的 JPEG 预览。') end
            checkCancelled(isCancelled)
            handle = io.open(path, 'rb')
            if not handle then fail('无法读取已渲染的 JPEG 预览。') end
            bytes = handle:read(MAX_BYTES + 1) -- Bounded even if LR ignores its settings.
            local closed = handle:close()
            if not closed then fail('无法关闭预览文件。') end
            handle = nil
            local width, height = jpegDimensions(bytes)
            if math.max(width, height) > MAX_EDGE then
                fail('导出预览长边仍超过 1024 像素，已拒绝上传。')
            end
        end
        if count ~= 1 then fail('Lightroom 未导出唯一的照片预览。') end
        checkCancelled(isCancelled)
        return bytes
    end)
    -- Finally: attempt both close and recursive deletion even if either fails.
    local closeOK = true
    if handle then
        local succeeded, closed = tasks.pcall(function() return handle:close() end)
        closeOK = succeeded and closed ~= nil and closed ~= false
    end
    local cleanupOK = true
    if directory then
        local succeeded, removed = tasks.pcall(function()
            if files.exists(directory) then files.delete(directory) end -- SDK deletes contents recursively.
            return not files.exists(directory)
        end)
        cleanupOK = succeeded and removed
    end
    if not closeOK or not cleanupOK then
        fail('预览临时文件清理失败，请检查临时目录权限；本次结果已丢弃。')
    end
    if not ok then fail(result) end
    checkCancelled(isCancelled)
    return result
end

function PhotoContext.capture(isCancelled)
    if isCancelled ~= nil and type(isCancelled) ~= 'function' then fail('isCancelled 必须是函数。') end
    checkCancelled(isCancelled)
    local application, files = sdk('LrApplication'), sdk('LrFileUtils')
    local tasks, date = sdk('LrTasks'), sdk('LrDate')
    method(tasks, 'pcall', 'LrTasks')
    method(tasks, 'sleep', 'LrTasks')
    method(date, 'currentTime', 'LrDate')
    local catalog = method(application, 'activeCatalog', 'LrApplication')()
    if not catalog then fail('没有可用的 Lightroom 目录。') end
    local photo = targetPhoto(catalog)
    if not photo then fail('请先选择一张要调整的照片。') end
    for _, name in ipairs({ 'getDevelopSettings', 'requestJpegThumbnail', 'applyDevelopSettings', 'getRawMetadata' }) do
        method(photo, name, 'LrPhoto')
    end
    local path = photo:getRawMetadata('path')
    local fileFormat = photo:getRawMetadata('fileFormat')
    local virtual = photo:getRawMetadata('isVirtualCopy')
    checkCancelled(isCancelled)
    if type(fileFormat) ~= 'string' or fileFormat == '' then fail('无法读取照片文件格式。') end
    if fileFormat:upper() == 'VIDEO' then fail('不支持视频，请选择一张原始照片。') end
    if virtual then fail('不支持虚拟副本，请选择原始照片。') end
    if type(path) ~= 'string' or path == '' or method(files, 'exists', 'LrFileUtils')(path) ~= 'file' then
        fail('找不到原始照片文件，请先连接原片所在磁盘。')
    end
    local settings = photo:getDevelopSettings()
    if type(settings) ~= 'table' then fail('无法读取照片的完整开发参数。') end
    local snapshot = { catalog = catalog, photo = photo, path = path, fileFormat = fileFormat, settings = copy(settings) }
    if type(catalog.getPath) == 'function' then snapshot.catalogPath = catalog:getPath() end
    cancellations[snapshot] = isCancelled
    PhotoContext.assertUnchanged(snapshot)
    local bytes = thumbnail(photo, isCancelled, tasks, date)
    if bytes == nil then
        -- Thumbnail is only a preflight, never the uploaded image. Metadata
        -- changes can invalidate its cache without preventing a fresh render.
        snapshot.thumbnailMissing = true
    else
        jpegDimensions(bytes)
    end
    -- Conservative orientation policy: ALWAYS fall back to LR rendering, not
    -- just for >1024 thumbnails. Some previews are already upright, but the
    -- SDK thumbnail contract does not guarantee orientation metadata. Stripping
    -- APP1 first could also lose an existing Orientation tag.
    -- Export bakes rotation into pixels; only then is stripping metadata safe.
    bytes = exportPreview(snapshot, isCancelled, tasks, date, files)
    -- LR may refresh derived fields while rendering. Establish the full-table
    -- baseline AFTER a successful export, then immediately reread it through the
    -- existing identity/path/cancellation and exact drift guard. No field is
    -- excluded and all later receive/apply/pending checks remain unchanged.
    local rendered = photo:getDevelopSettings()
    if type(rendered) ~= 'table' then fail('无法读取照片的完整开发参数。') end
    snapshot.settings = copy(rendered)
    PhotoContext.assertUnchanged(snapshot)
    checkCancelled(isCancelled)
    local stripped, clean = pcall(Jpeg.stripMetadata, bytes) -- Pure/non-yielding.
    if not stripped then fail('JPEG 元数据清理失败，已拒绝上传。') end
    local width, height = jpegDimensions(clean)
    if math.max(width, height) > MAX_EDGE then fail('预览长边超过 1024 像素，已拒绝上传。') end
    method(Params, 'current', 'Params')
    method(Params, 'describe', 'Params')
    -- Params owns the scalar mapping (RAW Temp reads Temperature). Do not
    -- whitelist or rename the full snapshot, and never give Params the path.
    snapshot.current = Params.current(snapshot.settings)
    snapshot.settingsText = Params.describe(snapshot.settings)
    snapshot.jpegBase64 = Base64.encode(clean)
    PhotoContext.assertUnchanged(snapshot)
    checkCancelled(isCancelled)
    -- These describe only the final sRGB export, never the thumbnail preflight.
    snapshot.rendered_by_lr, snapshot.width, snapshot.height = true, width, height
    snapshot.color_space = 'sRGB'
    return snapshot
end

return PhotoContext
